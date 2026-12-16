from __future__ import annotations

import asyncio
import datetime as dt
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.ext.asyncio import create_async_engine

from app.calculators.summary import SummaryCalculator
from app.config import settings
from app.infrastructure.db import (
    ActionLogModel,
    AnalyticsSummaryModel,
    KtuRecordModel,
    TaskDwellTimeModel,
    UserTaskLoadModel,
    async_session_factory,
    engine,
)
from app.infrastructure.php_client import PHPClient, PHPClientError, PHPNotFoundError
from app.infrastructure.redis_client import RedisClient, RedisUnavailableError, StreamEvent
from app.infrastructure.repositories import (
    ActionLogRepository,
    AnalyticsSummaryRepository,
    KtuRepository,
    TaskDwellTimeRepository,
    UserTaskLoadRepository,
)
from app.orchestration.event_processor import build_default_event_processor
from app.orchestration.rebuild_service import RebuildDataError, RebuildLockError, RebuildService
from app.worker import AnalyticsWorker

PROJECT_A = 9951
PROJECT_B = 9952
BOARD_A = 9961
BOARD_B = 9962
COMPANY_ID = 9971
USER_1 = 999501
USER_2 = 999502
TASK_A1 = 995101
TASK_A2 = 995102
TASK_B1 = 995201
COL_TODO = 10
COL_PROGRESS = 11
COL_DONE = 12
COL_DONE_2 = 13


async def _wipe_all_analytics_tables() -> None:
    async with async_session_factory() as session:
        await session.execute(delete(TaskDwellTimeModel))
        await session.execute(delete(UserTaskLoadModel))
        await session.execute(delete(KtuRecordModel))
        await session.execute(delete(AnalyticsSummaryModel))
        await session.execute(delete(ActionLogModel))
        await session.commit()


async def _snapshot_derived_tables() -> dict[str, list[tuple[Any, ...]]]:
    async with async_session_factory() as session:
        dwell_rows = list(
            (
                await session.scalars(
                    select(TaskDwellTimeModel).order_by(
                        TaskDwellTimeModel.task_id.asc(),
                        TaskDwellTimeModel.entered_at.asc(),
                        TaskDwellTimeModel.column_id.asc(),
                    ),
                )
            ).all(),
        )
        load_rows = list(
            (
                await session.scalars(
                    select(UserTaskLoadModel).order_by(
                        UserTaskLoadModel.user_id.asc(),
                        UserTaskLoadModel.project_id.asc(),
                        UserTaskLoadModel.date.asc(),
                    ),
                )
            ).all(),
        )
        ktu_rows = list(
            (
                await session.scalars(
                    select(KtuRecordModel).order_by(
                        KtuRecordModel.project_id.asc(),
                        KtuRecordModel.period_start.asc(),
                        KtuRecordModel.user_id.asc(),
                    ),
                )
            ).all(),
        )
        summary_rows = list(
            (
                await session.scalars(
                    select(AnalyticsSummaryModel).order_by(
                        AnalyticsSummaryModel.scope_type.asc(),
                        AnalyticsSummaryModel.scope_id.asc(),
                        AnalyticsSummaryModel.period_start.asc(),
                        AnalyticsSummaryModel.period_end.asc(),
                        AnalyticsSummaryModel.metric_key.asc(),
                    ),
                )
            ).all(),
        )

    return {
        "dwell_time": [
            (
                r.task_id,
                r.column_id,
                r.project_id,
                r.board_id,
                r.entered_at,
                r.left_at,
                r.dwell_seconds,
                r.user_id,
            )
            for r in dwell_rows
        ],
        "user_task_load": [
            (
                r.user_id,
                r.project_id,
                r.date,
                r.total_tasks,
                r.active_tasks,
                r.completed_tasks,
            )
            for r in load_rows
        ],
        "ktu_records": [
            (
                r.user_id,
                r.project_id,
                r.period_start,
                r.period_end,
                Decimal(r.user_sp_sum),
                Decimal(r.total_sp_sum),
                Decimal(r.ktu_value),
            )
            for r in ktu_rows
        ],
        "analytics_summary": [
            (
                r.scope_type,
                r.scope_id,
                r.metric_key,
                Decimal(r.metric_value),
                r.period_start,
                r.period_end,
            )
            for r in summary_rows
            if r.period_start is None or r.period_start >= dt.date(1971, 1, 1)
        ],
    }


def _make_mock_php_client(
    *,
    task_a1_sp: int = 5,
    task_a2_sp: int = 5,
    task_b1_complexity: int = 4,
) -> PHPClient:
    """Создаёт mock PHPClient с реальным контрактом DTO (BoardColumnDto, TaskDto, StickerDto)."""

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/board/{BOARD_A}/column":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": COL_TODO, "name": "To Do", "isFinal": False},
                        {"id": COL_PROGRESS, "name": "In Progress", "isFinal": False},
                        {"id": COL_DONE, "name": "Done", "isFinal": True},
                        {"id": COL_DONE_2, "name": "Archived", "isFinal": True},
                    ],
                },
            )
        if path == f"/board/{BOARD_B}/column":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": COL_TODO, "name": "To Do", "isFinal": False},
                        {"id": COL_PROGRESS, "name": "In Progress", "isFinal": False},
                        {"id": COL_DONE, "name": "Done", "isFinal": True},
                    ],
                },
            )
        if path == f"/project/{PROJECT_A}/board":
            return httpx.Response(200, json={"items": [{"id": BOARD_A, "projectId": PROJECT_A}]})
        if path == f"/project/{PROJECT_B}/board":
            return httpx.Response(200, json={"items": [{"id": BOARD_B, "projectId": PROJECT_B}]})
        if path == f"/project/{PROJECT_A}/member":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"projectId": PROJECT_A, "userId": USER_1, "role": "developer"},
                        {"projectId": PROJECT_A, "userId": USER_2, "role": "developer"},
                    ],
                },
            )
        if path == f"/project/{PROJECT_B}/member":
            return httpx.Response(
                200,
                json={"items": [{"projectId": PROJECT_B, "userId": USER_1, "role": "owner"}]},
            )
        if path == "/task-priority":
            return httpx.Response(200, json={"items": []})
        if path == "/task" and request.url.params.get("boardId") == str(BOARD_A):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": TASK_A1,
                            "boardId": BOARD_A,
                            "columnId": COL_DONE,
                            "assignedTo": USER_1,
                            "createdAt": "2026-11-10 09:00:00",
                            "updatedAt": "2026-11-10 12:00:00",
                            "deletedAt": None,
                        },
                        {
                            "id": TASK_A2,
                            "boardId": BOARD_A,
                            "columnId": COL_TODO,
                            "assignedTo": USER_2,
                            "createdAt": "2026-11-10 11:00:00",
                            "updatedAt": "2026-11-10 13:00:00",
                            "deletedAt": None,
                        },
                    ],
                },
            )
        if path == "/task" and request.url.params.get("boardId") == str(BOARD_B):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": TASK_B1,
                            "boardId": BOARD_B,
                            "columnId": COL_DONE,
                            "assignedTo": USER_1,
                            "createdAt": "2026-10-15 09:00:00",
                            "updatedAt": "2026-10-15 10:00:00",
                            "deletedAt": None,
                        },
                    ],
                },
            )
        if path == f"/task/{TASK_A1}":
            return httpx.Response(
                200,
                json={
                    "item": {
                        "id": TASK_A1,
                        "boardId": BOARD_A,
                        "columnId": COL_DONE,
                        "createdBy": USER_1,
                        "assignedTo": USER_1,
                        "createdAt": "2026-11-10 09:00:00",
                        "updatedAt": "2026-11-10 12:00:00",
                        "deletedAt": None,
                    },
                },
            )
        if path == f"/task/{TASK_A2}":
            return httpx.Response(
                200,
                json={
                    "item": {
                        "id": TASK_A2,
                        "boardId": BOARD_A,
                        "columnId": COL_TODO,
                        "createdBy": USER_2,
                        "assignedTo": USER_2,
                        "createdAt": "2026-11-10 11:00:00",
                        "updatedAt": "2026-11-10 13:00:00",
                        "deletedAt": None,
                    },
                },
            )
        if path == f"/task/{TASK_B1}":
            return httpx.Response(
                200,
                json={
                    "item": {
                        "id": TASK_B1,
                        "boardId": BOARD_B,
                        "columnId": COL_DONE,
                        "createdBy": USER_1,
                        "assignedTo": USER_1,
                        "createdAt": "2026-10-15 09:00:00",
                        "updatedAt": "2026-10-15 10:00:00",
                        "deletedAt": None,
                    },
                },
            )
        if path == f"/task/{TASK_A1}/sticker":
            return httpx.Response(
                200,
                json={"items": [{"id": 1, "name": "SP", "data": {"value": task_a1_sp}}]},
            )
        if path == f"/task/{TASK_A2}/sticker":
            return httpx.Response(
                200,
                json={"items": [{"id": 2, "name": "SP", "data": {"value": task_a2_sp}}]},
            )
        if path == f"/task/{TASK_B1}/sticker":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": 3, "name": "complexity", "data": {"value": task_b1_complexity}},
                    ],
                },
            )
        return httpx.Response(404)

    return PHPClient(
        base_url="http://webserver",
        retry_backoff=0.01,
        transport=httpx.MockTransport(handler),
    )


@pytest_asyncio.fixture
async def clean_db() -> AsyncIterator[None]:
    """Очищает таблицы аналитики перед и после теста для полной изоляции."""
    await _wipe_all_analytics_tables()
    try:
        yield
    finally:
        await _wipe_all_analytics_tables()
        await engine.dispose()


async def _seed_two_projects_action_log() -> None:
    """Сидирует события двух проектов строго в реальном формате PHP-слушателей."""
    day_nov = dt.date(2026, 11, 10)
    day_oct = dt.date(2026, 10, 15)

    t_oct_09 = dt.datetime.combine(day_oct, dt.time(9, 0, 0))
    t_oct_10 = dt.datetime.combine(day_oct, dt.time(10, 0, 0))
    t_nov_09 = dt.datetime.combine(day_nov, dt.time(9, 0, 0))
    t_nov_10 = dt.datetime.combine(day_nov, dt.time(10, 0, 0))
    t_nov_11 = dt.datetime.combine(day_nov, dt.time(11, 0, 0))
    t_nov_12 = dt.datetime.combine(day_nov, dt.time(12, 0, 0))
    t_nov_13 = dt.datetime.combine(day_nov, dt.time(13, 0, 0))

    async with async_session_factory() as session:
        session.add_all(
            [
                # Вставляем намеренно не по порядку created_at, чтобы проверить сортировку ASC.
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskMovedToColumn",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"oldColumnId": COL_PROGRESS, "newColumnId": COL_DONE},
                    created_at=t_nov_12,
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskCreated",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"column_id": COL_TODO, "assignedTo": USER_1},
                    created_at=t_nov_09,
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskMovedToColumn",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"oldColumnId": COL_TODO, "newColumnId": COL_PROGRESS},
                    created_at=t_nov_10,
                ),
                ActionLogModel(
                    user_id=USER_2,
                    action_type="TaskCreated",
                    entity_type="Task",
                    entity_id=TASK_A2,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"column_id": COL_TODO, "assignedTo": USER_2},
                    created_at=t_nov_11,
                ),
                ActionLogModel(
                    user_id=USER_2,
                    action_type="StickerAttachedToTask",
                    entity_type="Task",
                    entity_id=TASK_A2,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"stickerId": 2},
                    created_at=t_nov_13,
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="CommentAdded",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"commentId": 42},
                    created_at=t_nov_13,
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskCreated",
                    entity_type="Task",
                    entity_id=TASK_B1,
                    project_id=PROJECT_B,
                    board_id=BOARD_B,
                    company_id=COMPANY_ID,
                    metadata_={"column_id": COL_TODO, "assignedTo": USER_1},
                    created_at=t_oct_09,
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskMovedToColumn",
                    entity_type="Task",
                    entity_id=TASK_B1,
                    project_id=PROJECT_B,
                    board_id=BOARD_B,
                    company_id=COMPANY_ID,
                    metadata_={"oldColumnId": COL_TODO, "newColumnId": COL_DONE},
                    created_at=t_oct_10,
                ),
            ],
        )
        await session.commit()


@pytest.mark.asyncio
async def test_rebuild_empty_action_log_does_not_fail_and_clears_stale_data(
    clean_db: None,
) -> None:
    """DoD: rebuild не падает на пустой analytics_action_log и очищает устаревшие данные."""
    async with async_session_factory() as session:
        session.add(
            TaskDwellTimeModel(
                task_id=TASK_A1,
                column_id=COL_TODO,
                project_id=PROJECT_A,
                board_id=BOARD_A,
                entered_at=dt.datetime(2026, 11, 1, 10, 0, 0),
                left_at=None,
                dwell_seconds=None,
                user_id=USER_1,
            ),
        )
        session.add(
            UserTaskLoadModel(
                user_id=USER_1,
                project_id=PROJECT_A,
                date=dt.date(2026, 11, 1),
                total_tasks=3,
                active_tasks=2,
                completed_tasks=1,
            ),
        )
        await session.commit()

    service = RebuildService(engine, batch_size=10)
    result = await service.rebuild()

    assert result.status == "completed"
    assert result.processed_events == 0
    assert result.batches_processed == 0
    assert result.skipped_events == 0
    assert result.dwell_time_records == 0
    assert result.task_load_records == 0
    assert result.ktu_records == 0
    assert result.summary_records == 0

    snapshot = await _snapshot_derived_tables()
    assert snapshot == {
        "dwell_time": [],
        "user_task_load": [],
        "ktu_records": [],
        "analytics_summary": [],
    }


@pytest.mark.asyncio
async def test_full_rebuild_batches_chronological_and_idempotent(clean_db: None) -> None:
    """DoD: батчевый пересчёт в порядке created_at ASC, id ASC идемпотентен при повторе."""
    await _seed_two_projects_action_log()
    php_client = _make_mock_php_client()
    await php_client.connect()
    try:
        service = RebuildService(engine, php_client=php_client, batch_size=2)

        first = await service.rebuild()
        assert first.status == "completed"
        assert first.processed_events == 8
        assert first.batches_processed == 4
        assert first.skipped_events == 0
        assert first.dwell_time_records > 0
        assert first.task_load_records > 0
        assert first.ktu_records == 3
        assert first.summary_records > 0

        snapshot_first = await _snapshot_derived_tables()

        dwell_a1 = [r for r in snapshot_first["dwell_time"] if r[0] == TASK_A1]
        assert [(r[1], r[6]) for r in dwell_a1] == [
            (COL_TODO, 3600),
            (COL_PROGRESS, 7200),
            (COL_DONE, None),
        ]

        dwell_b1 = [r for r in snapshot_first["dwell_time"] if r[0] == TASK_B1]
        assert [(r[1], r[6]) for r in dwell_b1] == [(COL_TODO, 3600), (COL_DONE, None)]

        ktu_proj_a = [r for r in snapshot_first["ktu_records"] if r[1] == PROJECT_A]
        ktu_by_user_a = {r[0]: (r[4], r[5], r[6]) for r in ktu_proj_a}
        assert ktu_by_user_a[USER_1] == (Decimal("5.00"), Decimal("10.00"), Decimal("50.00"))
        assert ktu_by_user_a[USER_2] == (Decimal("0.00"), Decimal("10.00"), Decimal("0.00"))

        ktu_proj_b = [r for r in snapshot_first["ktu_records"] if r[1] == PROJECT_B]
        assert len(ktu_proj_b) == 1
        assert ktu_proj_b[0][0] == USER_1
        assert ktu_proj_b[0][6] == Decimal("100.00")

        second = await service.rebuild()
        snapshot_second = await _snapshot_derived_tables()

        assert second.processed_events == first.processed_events
        assert second.dwell_time_records == first.dwell_time_records
        assert second.task_load_records == first.task_load_records
        assert second.ktu_records == first.ktu_records
        assert second.summary_records == first.summary_records
        assert snapshot_second == snapshot_first
    finally:
        await php_client.close()


@pytest.mark.asyncio
async def test_filtered_rebuild_by_project_is_idempotent_and_preserves_other_projects(
    clean_db: None,
) -> None:
    """rebuild(project_id) сохраняет carry-forward нагрузку и синхронизирует сводки."""
    await _seed_two_projects_action_log()
    php_client = _make_mock_php_client()
    await php_client.connect()
    try:
        service = RebuildService(engine, php_client=php_client, batch_size=3)

        await service.rebuild()
        baseline = await _snapshot_derived_tables()

        nov_day = dt.date(2026, 11, 10)
        user1_nov_total = [
            r
            for r in baseline["user_task_load"]
            if r[0] == USER_1 and r[1] is None and r[2] == nov_day
        ]
        assert user1_nov_total == [(USER_1, None, nov_day, 2, 0, 2)]

        async with async_session_factory() as session:
            await session.execute(
                delete(KtuRecordModel).where(KtuRecordModel.project_id == PROJECT_A),
            )
            await session.commit()

        res_1 = await service.rebuild(project_id=PROJECT_A)
        snap_1 = await _snapshot_derived_tables()

        res_2 = await service.rebuild(project_id=PROJECT_A)
        snap_2 = await _snapshot_derived_tables()

        assert res_1.processed_events == 6
        assert res_2.processed_events == 6
        assert snap_1 == baseline
        assert snap_2 == baseline

        async with async_session_factory() as session:
            session.add(
                ActionLogModel(
                    user_id=USER_1,
                    action_type="CommentAdded",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"commentId": 99},
                    created_at=dt.datetime(2026, 11, 10, 14, 0, 0),
                ),
            )
            await session.commit()

        res_new = await service.rebuild(project_id=PROJECT_A)
        assert res_new.processed_events == 7
        snap_after_project_rebuild = await _snapshot_derived_tables()

        await service.rebuild()
        snap_after_full_rebuild = await _snapshot_derived_tables()
        assert snap_after_project_rebuild == snap_after_full_rebuild
    finally:
        await php_client.close()


@pytest.mark.asyncio
async def test_project_rebuild_reconciles_same_day_cross_project_summaries(
    clean_db: None,
) -> None:
    """rebuild(project_id) в день с двумя проектами синхронизирует system/company/user."""
    await _seed_two_projects_action_log()
    async with async_session_factory() as session:
        session.add(
            ActionLogModel(
                user_id=USER_1,
                action_type="CommentAdded",
                entity_type="Task",
                entity_id=TASK_B1,
                project_id=PROJECT_B,
                board_id=BOARD_B,
                company_id=COMPANY_ID,
                metadata_={"commentId": 77},
                created_at=dt.datetime(2026, 11, 10, 15, 0, 0),
            ),
        )
        await session.commit()

    php_client = _make_mock_php_client()
    await php_client.connect()
    try:
        service = RebuildService(engine, php_client=php_client, batch_size=2)
        await service.rebuild()

        async with async_session_factory() as session:
            session.add(
                ActionLogModel(
                    user_id=USER_2,
                    action_type="CommentAdded",
                    entity_type="Task",
                    entity_id=TASK_A2,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"commentId": 88},
                    created_at=dt.datetime(2026, 11, 10, 16, 0, 0),
                ),
            )
            await session.commit()

        await service.rebuild(project_id=PROJECT_A)
        snap_proj_1 = await _snapshot_derived_tables()

        await service.rebuild(project_id=PROJECT_A)
        snap_proj_2 = await _snapshot_derived_tables()
        assert snap_proj_1 == snap_proj_2

        await service.rebuild()
        snap_full = await _snapshot_derived_tables()
        assert snap_proj_1 == snap_full
    finally:
        await php_client.close()


@pytest.mark.asyncio
async def test_filtered_rebuild_by_period_is_idempotent_and_preserves_other_dates(
    clean_db: None,
) -> None:
    """Фильтрованный rebuild по периоду полностью совпадает с полным и идемпотентен."""
    await _seed_two_projects_action_log()
    php_client = _make_mock_php_client()
    await php_client.connect()
    try:
        service = RebuildService(engine, php_client=php_client, batch_size=2)

        await service.rebuild()
        baseline = await _snapshot_derived_tables()

        nov_start = dt.date(2026, 11, 1)
        nov_end = dt.date(2026, 11, 30)

        res_1 = await service.rebuild(period_start=nov_start, period_end=nov_end)
        snap_1 = await _snapshot_derived_tables()

        res_2 = await service.rebuild(period_start=nov_start, period_end=nov_end)
        snap_2 = await _snapshot_derived_tables()

        assert res_1.processed_events == 6
        assert res_2.processed_events == 6
        assert snap_1 == baseline
        assert snap_2 == baseline
    finally:
        await php_client.close()


@pytest.mark.asyncio
async def test_period_rebuild_preserves_pre_period_task_state_for_reopen_and_delete(
    clean_db: None,
) -> None:
    """Периодный rebuild сохраняет состояние задач, созданных и завершённых до period_start."""
    await _seed_two_projects_action_log()
    async with async_session_factory() as session:
        session.add(
            ActionLogModel(
                user_id=USER_1,
                action_type="TaskMovedToColumn",
                entity_type="Task",
                entity_id=TASK_B1,
                project_id=PROJECT_B,
                board_id=BOARD_B,
                company_id=COMPANY_ID,
                metadata_={"oldColumnId": COL_DONE, "newColumnId": COL_PROGRESS},
                created_at=dt.datetime(2026, 11, 10, 14, 0, 0),
            ),
        )
        await session.commit()

    php_client = _make_mock_php_client()
    await php_client.connect()
    try:
        service = RebuildService(engine, php_client=php_client, batch_size=2)
        await service.rebuild()
        baseline = await _snapshot_derived_tables()

        nov_start = dt.date(2026, 11, 1)
        nov_end = dt.date(2026, 11, 30)
        await service.rebuild(period_start=nov_start, period_end=nov_end)
        snap_1 = await _snapshot_derived_tables()

        await service.rebuild(period_start=nov_start, period_end=nov_end)
        snap_2 = await _snapshot_derived_tables()

        assert snap_1 == baseline
        assert snap_2 == baseline
    finally:
        await php_client.close()


@pytest.mark.asyncio
async def test_rebuild_aborts_and_rolls_back_all_tables_on_php_503(
    clean_db: None,
) -> None:
    """При 503 от PHP API на запросе колонок rebuild откатывает транзакцию и сохраняет нагрузку."""
    day = dt.date(2026, 11, 10)
    async with async_session_factory() as session:
        session.add_all(
            [
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskCreated",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"column_id": COL_TODO, "assignedTo": USER_1},
                    created_at=dt.datetime.combine(day, dt.time(9, 0, 0)),
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskMovedToColumn",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"oldColumnId": COL_TODO, "newColumnId": COL_DONE},
                    created_at=dt.datetime.combine(day, dt.time(11, 0, 0)),
                ),
            ],
        )
        await session.commit()

    php_ok = _make_mock_php_client(task_a1_sp=8, task_a2_sp=0)
    await php_ok.connect()
    try:
        res_php = await RebuildService(engine, php_client=php_ok).rebuild(project_id=PROJECT_A)
        assert res_php.ktu_records == 2
        snap_php = await _snapshot_derived_tables()
        assert snap_php["user_task_load"] == [
            (USER_1, None, day, 1, 0, 1),
            (USER_1, PROJECT_A, day, 1, 0, 1),
        ]
        ktu_by_user = {r[0]: (r[4], r[6]) for r in snap_php["ktu_records"]}
        assert ktu_by_user[USER_1] == (Decimal("8.00"), Decimal("100.00"))
        assert ktu_by_user[USER_2] == (Decimal("0.00"), Decimal("0.00"))
    finally:
        await php_ok.close()

    php_503_calls = 0

    async def failing_columns_handler(request: httpx.Request) -> httpx.Response:
        nonlocal php_503_calls
        if request.url.path == f"/board/{BOARD_A}/column":
            php_503_calls += 1
            return httpx.Response(503, json={"error": "Service Unavailable"})
        return httpx.Response(503, json={"error": "Service Unavailable"})

    php_broken = PHPClient(
        base_url="http://webserver",
        max_retries=1,
        retry_backoff=0.01,
        transport=httpx.MockTransport(failing_columns_handler),
    )
    await php_broken.connect()
    try:
        with pytest.raises(PHPClientError):
            await RebuildService(engine, php_client=php_broken).rebuild(project_id=PROJECT_A)
        assert php_503_calls >= 1
        assert await _snapshot_derived_tables() == snap_php

        with pytest.raises(PHPClientError):
            await RebuildService(engine, php_client=php_broken).rebuild()
        assert await _snapshot_derived_tables() == snap_php
    finally:
        await php_broken.close()


@pytest.mark.asyncio
async def test_rebuild_without_php_client_skips_ktu_and_replays_events(clean_db: None) -> None:
    """Без PHPClient пересчёт проигрывает события в dwell/task_load/summary и пропускает КТУ."""
    await _seed_two_projects_action_log()
    res = await RebuildService(engine, batch_size=2).rebuild()
    assert res.status == "completed"
    assert res.processed_events == 8
    assert res.skipped_events == 0
    assert res.dwell_time_records > 0
    assert res.ktu_records == 0

    snap = await _snapshot_derived_tables()
    assert snap["ktu_records"] == []


@pytest.mark.asyncio
async def test_rebuild_task_created_directly_in_final_column(clean_db: None) -> None:
    """TaskCreated сразу в финальной колонке обогащается is_final через PHPClient."""
    oct_15 = dt.date(2026, 10, 15)
    nov_10 = dt.date(2026, 11, 10)
    async with async_session_factory() as session:
        session.add_all(
            [
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskCreated",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"column_id": COL_DONE, "assignedTo": USER_1},
                    created_at=dt.datetime.combine(oct_15, dt.time(9, 0, 0)),
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskMovedToColumn",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"oldColumnId": COL_DONE, "newColumnId": COL_PROGRESS},
                    created_at=dt.datetime.combine(nov_10, dt.time(10, 0, 0)),
                ),
            ],
        )
        await session.commit()

    php_client = _make_mock_php_client()
    await php_client.connect()
    try:
        service = RebuildService(engine, php_client=php_client, batch_size=2)
        await service.rebuild()
        baseline = await _snapshot_derived_tables()

        load_proj = [r for r in baseline["user_task_load"] if r[0] == USER_1 and r[1] == PROJECT_A]
        assert load_proj == [
            (USER_1, PROJECT_A, oct_15, 1, 0, 1),
            (USER_1, PROJECT_A, nov_10, 1, 1, 0),
        ]

        await service.rebuild(period_start=dt.date(2026, 11, 1), period_end=dt.date(2026, 11, 30))
        snap_period = await _snapshot_derived_tables()
        assert snap_period == baseline
    finally:
        await php_client.close()


@pytest.mark.asyncio
async def test_rebuild_invalidates_redis_cache_preserves_stream_and_degrades_gracefully(
    clean_db: None,
) -> None:
    """Сбрасывает устаревший кэш Redis, не трогая стрим analytics:events, и переживает отказ."""
    redis_client = RedisClient(redis_url=settings.redis_url)
    await redis_client.connect()
    stale_key = f"analytics:summary:project:{PROJECT_A}:all:all"
    stream_name = "analytics:events"
    msg_id: str | None = None
    try:
        await redis_client.set_cache(stale_key, {"stale": True}, ttl=60)
        msg_id = await redis_client.publish_event(
            {"event_type": "TaskCreated", "entity_type": "Task", "entity_id": TASK_A1},
            stream=stream_name,
        )
        assert await redis_client.get_cache(stale_key) == {"stale": True}

        result = await RebuildService(engine, redis_client=redis_client).rebuild()
        assert result.cache_keys_invalidated >= 1
        assert await redis_client.get_cache(stale_key) is None

        raw_client = redis_client._get_client()
        assert await raw_client.exists(stream_name) == 1
    finally:
        if msg_id is not None:
            await redis_client._get_client().xdel(stream_name, msg_id)
        await redis_client.close()

    class BrokenRedisClient(RedisClient):
        async def invalidate_by_pattern(self, pattern: str) -> int:
            raise RedisUnavailableError(f"Redis down for {pattern}")

    degraded = await RebuildService(
        engine,
        redis_client=BrokenRedisClient(redis_url=settings.redis_url),
    ).rebuild()
    assert degraded.status == "completed"
    assert degraded.cache_keys_invalidated == 0


@pytest.mark.asyncio
async def test_rebuild_rolls_back_atomically_on_mid_replay_failure(
    clean_db: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """При сбое в середине пересчёта транзакция откатывается и старые данные сохраняются."""
    await _seed_two_projects_action_log()
    php_client = _make_mock_php_client()
    await php_client.connect()
    try:
        service = RebuildService(engine, php_client=php_client, batch_size=2)

        await service.rebuild()
        before_failure = await _snapshot_derived_tables()
        assert len(before_failure["dwell_time"]) > 0

        calls = 0
        original_replay = service._replay_single_event

        async def failing_replay(*args: Any, **kwargs: Any) -> bool:
            nonlocal calls
            calls += 1
            if calls == 3:
                raise RuntimeError("simulated mid-rebuild failure")
            return await original_replay(*args, **kwargs)

        monkeypatch.setattr(service, "_replay_single_event", failing_replay)

        with pytest.raises(RuntimeError, match="simulated mid-rebuild failure"):
            await service.rebuild()

        after_failure = await _snapshot_derived_tables()
        assert after_failure == before_failure
    finally:
        await php_client.close()


@pytest.mark.asyncio
async def test_rebuild_validation_errors_and_malformed_events(clean_db: None) -> None:
    """Проверяет валидацию аргументов RebuildService и устойчивость к битым событиям."""
    with pytest.raises(ValueError, match="batch_size"):
        RebuildService(engine, batch_size=0)
    with pytest.raises(ValueError, match="lock_timeout_seconds"):
        RebuildService(engine, lock_timeout_seconds=0)

    service = RebuildService(engine)
    with pytest.raises(ValueError, match="batch_size"):
        await service.rebuild(batch_size=0)
    with pytest.raises(ValueError, match="project_id"):
        await service.rebuild(project_id=0)
    with pytest.raises(ValueError, match="period_start"):
        await service.rebuild(
            period_start=dt.date(2026, 11, 20),
            period_end=dt.date(2026, 11, 10),
        )

    async with async_session_factory() as session:
        session.add_all(
            [
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskCreated",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"column_id": COL_TODO, "assignedTo": "not-an-int"},
                    created_at=dt.datetime(2026, 11, 10, 9, 0, 0),
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskCreated",
                    entity_type="Task",
                    entity_id=TASK_A2,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={},
                    created_at=dt.datetime(2026, 11, 10, 9, 5, 0),
                ),
            ],
        )
        await session.commit()

    result = await service.rebuild()
    assert result.status == "completed"
    assert result.processed_events == 0
    assert result.skipped_events == 2

    snapshot = await _snapshot_derived_tables()
    assert snapshot == {
        "dwell_time": [],
        "user_task_load": [],
        "ktu_records": [],
        "analytics_summary": [],
    }


@pytest.mark.asyncio
async def test_period_rebuild_open_ended_and_multi_month_preserves_all_ktu_months(
    clean_db: None,
) -> None:
    """Открытые и многомесячные периоды пересчитывают КТУ для всех затронутых месяцев."""
    await _seed_two_projects_action_log()
    php_client = _make_mock_php_client()
    await php_client.connect()
    try:
        service = RebuildService(engine, php_client=php_client, batch_size=2)

        await service.rebuild()
        baseline = await _snapshot_derived_tables()
        assert len(baseline["ktu_records"]) == 3

        await service.rebuild(period_start=dt.date(2026, 10, 1))
        assert await _snapshot_derived_tables() == baseline

        await service.rebuild(period_end=dt.date(2026, 11, 30))
        assert await _snapshot_derived_tables() == baseline

        await service.rebuild(
            period_start=dt.date(2026, 10, 10),
            period_end=dt.date(2026, 11, 20),
        )
        assert await _snapshot_derived_tables() == baseline
    finally:
        await php_client.close()


@pytest.mark.asyncio
async def test_task_moved_between_final_columns_syncs_task_load_and_summary(
    clean_db: None,
) -> None:
    """Перенос между финальными колонками и обратно синхронно обновляет task_load и summary."""
    day = dt.date(2026, 11, 10)
    async with async_session_factory() as session:
        session.add_all(
            [
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskCreated",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"column_id": COL_TODO, "assignedTo": USER_1},
                    created_at=dt.datetime.combine(day, dt.time(9, 0, 0)),
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskMovedToColumn",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"oldColumnId": COL_TODO, "newColumnId": COL_DONE},
                    created_at=dt.datetime.combine(day, dt.time(10, 0, 0)),
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskMovedToColumn",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"oldColumnId": COL_DONE, "newColumnId": COL_DONE_2},
                    created_at=dt.datetime.combine(day, dt.time(11, 0, 0)),
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskMovedToColumn",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"oldColumnId": COL_DONE_2, "newColumnId": COL_PROGRESS},
                    created_at=dt.datetime.combine(day, dt.time(12, 0, 0)),
                ),
            ],
        )
        await session.commit()

    php_client = _make_mock_php_client()
    await php_client.connect()
    try:
        await RebuildService(engine, php_client=php_client).rebuild()
    finally:
        await php_client.close()

    snap = await _snapshot_derived_tables()

    load_rows = [r for r in snap["user_task_load"] if r[0] == USER_1 and r[1] == PROJECT_A]
    assert load_rows == [(USER_1, PROJECT_A, day, 1, 1, 0)]

    proj_metrics = {
        r[2]: int(r[3])
        for r in snap["analytics_summary"]
        if r[0] == "project" and r[1] == PROJECT_A and r[4] == day
    }
    assert proj_metrics["total_tasks"] == 1
    assert proj_metrics["active_tasks"] == 1
    assert proj_metrics["completed_tasks"] == 0


@pytest.mark.asyncio
async def test_rebuild_passes_token_to_task_load_php_client(clean_db: None) -> None:
    """rebuild(token=...) пробрасывает токен в PHPClient на реальных событиях членства PHP."""
    day = dt.date(2026, 11, 10)
    async with async_session_factory() as session:
        session.add_all(
            [
                ActionLogModel(
                    user_id=USER_2,
                    action_type="ProjectMemberAdded",
                    entity_type="Project",
                    entity_id=PROJECT_A,
                    project_id=PROJECT_A,
                    board_id=None,
                    company_id=COMPANY_ID,
                    metadata_={"user_id": USER_1, "role": "developer"},
                    created_at=dt.datetime.combine(day, dt.time(9, 0, 0)),
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="CompanyMemberAdded",
                    entity_type="Company",
                    entity_id=COMPANY_ID,
                    project_id=None,
                    board_id=None,
                    company_id=COMPANY_ID,
                    metadata_={},
                    created_at=dt.datetime.combine(day, dt.time(10, 0, 0)),
                ),
            ],
        )
        await session.commit()

    seen_auth_headers: list[str | None] = []

    async def auth_handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization")
        seen_auth_headers.append(auth)
        if auth != "Bearer secret-rebuild-token":
            return httpx.Response(401, json={"error": "Unauthorized"})
        if request.url.path == f"/project/{PROJECT_A}/board":
            return httpx.Response(200, json={"items": [{"id": 1}, {"id": 2}]})
        if request.url.path in ("/board/1/column", "/board/2/column"):
            return httpx.Response(200, json={"items": []})
        if request.url.path in ("/task-priority", "/task", f"/project/{PROJECT_A}/member"):
            return httpx.Response(200, json={"items": []})
        return httpx.Response(404)

    php_client = PHPClient(
        base_url="http://webserver",
        max_retries=1,
        retry_backoff=0.01,
        transport=httpx.MockTransport(auth_handler),
    )
    await php_client.connect()
    try:
        res = await RebuildService(engine, php_client=php_client).rebuild(
            token="secret-rebuild-token",
        )
        assert res.processed_events == 2
        assert res.skipped_events == 0
        assert seen_auth_headers
        assert all(h == "Bearer secret-rebuild-token" for h in seen_auth_headers)
    finally:
        await php_client.close()

    snap = await _snapshot_derived_tables()
    user_all_time = {
        r[2]: int(r[3])
        for r in snap["analytics_summary"]
        if r[0] == "user" and r[1] == USER_1 and r[4] is None
    }
    assert user_all_time["active_projects_count"] == 1
    assert user_all_time["accessible_boards_count"] == 2
    assert user_all_time["companies_count"] == 1


@pytest.mark.asyncio
async def test_project_rebuild_on_deleted_project_refreshes_all_time_system_summary(
    clean_db: None,
) -> None:
    """rebuild(project_id=X) на удалённом проекте обновляет existing all-time сводки system."""
    await _seed_two_projects_action_log()
    php_client = _make_mock_php_client()
    await php_client.connect()
    try:
        service = RebuildService(engine, php_client=php_client)
        await service.rebuild()

        async with async_session_factory() as session:
            sum_calc = SummaryCalculator(
                summary_repository=AnalyticsSummaryRepository(session),
                action_log_repository=ActionLogRepository(session),
                dwell_time_repository=TaskDwellTimeRepository(session),
                task_load_repository=UserTaskLoadRepository(session),
                ktu_repository=KtuRepository(session),
            )
            await sum_calc.calculate_system_summary(use_cache=False, persist=True)
            await session.commit()

        async with async_session_factory() as session:
            await session.execute(
                delete(ActionLogModel).where(ActionLogModel.project_id == PROJECT_A),
            )
            await session.commit()

        await service.rebuild(project_id=PROJECT_A)
    finally:
        await php_client.close()

    snap = await _snapshot_derived_tables()

    sys_all_time = {
        r[2]: int(r[3])
        for r in snap["analytics_summary"]
        if r[0] == "system" and r[1] == 0 and r[4] is None
    }
    assert sys_all_time["total_actions"] == 2
    assert sys_all_time["total_tasks"] == 1


@pytest.mark.asyncio
async def test_project_rebuild_reconciles_sparse_dates_with_intermediate_other_project_events(
    clean_db: None,
) -> None:
    """rebuild(project_id=A) на разнесённых датах сохраняет промежуточное состояние задач B."""
    async with async_session_factory() as session:
        session.add_all(
            [
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskCreated",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"column_id": COL_TODO, "assignedTo": USER_1},
                    created_at=dt.datetime(2026, 11, 1, 9, 0, 0),
                ),
                ActionLogModel(
                    user_id=USER_2,
                    action_type="TaskCreated",
                    entity_type="Task",
                    entity_id=TASK_B1,
                    project_id=PROJECT_B,
                    board_id=BOARD_B,
                    company_id=COMPANY_ID,
                    metadata_={"column_id": COL_TODO, "assignedTo": USER_2},
                    created_at=dt.datetime(2026, 11, 5, 9, 0, 0),
                ),
                ActionLogModel(
                    user_id=USER_2,
                    action_type="TaskMovedToColumn",
                    entity_type="Task",
                    entity_id=TASK_B1,
                    project_id=PROJECT_B,
                    board_id=BOARD_B,
                    company_id=COMPANY_ID,
                    metadata_={"oldColumnId": COL_TODO, "newColumnId": COL_DONE},
                    created_at=dt.datetime(2026, 11, 10, 9, 0, 0),
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="CommentAdded",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"commentId": 10},
                    created_at=dt.datetime(2026, 11, 20, 10, 0, 0),
                ),
                ActionLogModel(
                    user_id=USER_2,
                    action_type="TaskMovedToColumn",
                    entity_type="Task",
                    entity_id=TASK_B1,
                    project_id=PROJECT_B,
                    board_id=BOARD_B,
                    company_id=COMPANY_ID,
                    metadata_={"oldColumnId": COL_DONE, "newColumnId": COL_PROGRESS},
                    created_at=dt.datetime(2026, 11, 20, 12, 0, 0),
                ),
            ],
        )
        await session.commit()

    php_client = _make_mock_php_client()
    await php_client.connect()
    try:
        service = RebuildService(engine, php_client=php_client, batch_size=2)
        await service.rebuild()
        baseline = await _snapshot_derived_tables()

        await service.rebuild(project_id=PROJECT_A)
        snap_after = await _snapshot_derived_tables()
        assert snap_after == baseline
    finally:
        await php_client.close()


@pytest.mark.asyncio
async def test_period_rebuild_closes_post_period_dwell_interval_without_duplicate_open(
    clean_db: None,
) -> None:
    """Периодный rebuild закрывает интервал событием после period_end без двух открытых строк."""
    t_jan01 = dt.datetime(2026, 1, 1, 10, 0, 0)
    t_jan05 = dt.datetime(2026, 1, 5, 10, 0, 0)
    t_jan08 = dt.datetime(2026, 1, 8, 10, 0, 0)
    t_jan10 = dt.datetime(2026, 1, 10, 10, 0, 0)

    task_revisit = 995103

    async with async_session_factory() as session:
        session.add_all(
            [
                # Сценарий из ревью: Jan 1 -> Jan 5 (col 11) -> Jan 10 (col 12), + no-op на Jan 8.
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskCreated",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"column_id": COL_TODO, "assignedTo": USER_1},
                    created_at=t_jan01,
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskMovedToColumn",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"oldColumnId": COL_TODO, "newColumnId": COL_PROGRESS},
                    created_at=t_jan05,
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskMovedToColumn",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"oldColumnId": COL_PROGRESS, "newColumnId": COL_PROGRESS},
                    created_at=t_jan08,
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskMovedToColumn",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"oldColumnId": COL_PROGRESS, "newColumnId": COL_DONE},
                    created_at=t_jan10,
                ),
                # Сценарий возврата в ту же колонку 10 после period_end (остаётся открытой).
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskCreated",
                    entity_type="Task",
                    entity_id=task_revisit,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"column_id": COL_TODO, "assignedTo": USER_1},
                    created_at=t_jan01,
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskMovedToColumn",
                    entity_type="Task",
                    entity_id=task_revisit,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"oldColumnId": COL_TODO, "newColumnId": COL_PROGRESS},
                    created_at=t_jan05,
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskMovedToColumn",
                    entity_type="Task",
                    entity_id=task_revisit,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"oldColumnId": COL_PROGRESS, "newColumnId": COL_TODO},
                    created_at=t_jan10,
                ),
            ],
        )
        await session.commit()

    php_client = _make_mock_php_client()
    await php_client.connect()
    try:
        service = RebuildService(engine, php_client=php_client, batch_size=2)
        await service.rebuild()
        baseline = await _snapshot_derived_tables()

        dwell_a1_base = [r for r in baseline["dwell_time"] if r[0] == TASK_A1]
        col11_base = [r for r in dwell_a1_base if r[1] == COL_PROGRESS]
        assert len(col11_base) == 1
        assert col11_base[0][5] == t_jan10
        assert col11_base[0][6] == 432000

        p_start = dt.date(2026, 1, 1)
        p_end = dt.date(2026, 1, 7)

        await service.rebuild(period_start=p_start, period_end=p_end)
        snap_after_1 = await _snapshot_derived_tables()
        await service.rebuild(period_start=p_start, period_end=p_end)
        snap_after_2 = await _snapshot_derived_tables()

        assert snap_after_1 == baseline
        assert snap_after_2 == baseline

        for tid in (TASK_A1, task_revisit):
            open_intervals = [r for r in snap_after_1["dwell_time"] if r[0] == tid and r[5] is None]
            assert len(open_intervals) <= 1

        # Проверяем также запуск периодного rebuild на пустой таблице dwell_time.
        async with async_session_factory() as session:
            await session.execute(delete(TaskDwellTimeModel))
            await session.commit()

        await service.rebuild(period_start=p_start, period_end=p_end)
        snap_from_empty = await _snapshot_derived_tables()
        col11_from_empty = [
            r for r in snap_from_empty["dwell_time"] if r[0] == TASK_A1 and r[1] == COL_PROGRESS
        ]
        assert len(col11_from_empty) == 1
        assert col11_from_empty[0][5] == t_jan10
        assert col11_from_empty[0][6] == 432000
        assert [r for r in snap_from_empty["dwell_time"] if r[0] == TASK_A1 and r[5] is None] == []
    finally:
        await php_client.close()


@pytest.mark.asyncio
async def test_project_rebuild_invalidates_redis_cache_for_all_reassigned_users(
    clean_db: None,
) -> None:
    """Project-only rebuild сбрасывает кэш Redis для инициатора, старого и нового исполнителей."""
    project_id = 701
    board_id = 711
    user_55 = 55
    user_66 = 66
    user_77 = 77
    actor_99 = 99
    unrelated_user = 888
    task_1 = 702001
    task_2 = 702002

    day = dt.date(2026, 1, 2)
    async with async_session_factory() as session:
        session.add_all(
            [
                ActionLogModel(
                    user_id=user_55,
                    action_type="TaskCreated",
                    entity_type="Task",
                    entity_id=task_1,
                    project_id=project_id,
                    board_id=board_id,
                    company_id=COMPANY_ID,
                    metadata_={"column_id": COL_TODO, "assignedTo": user_55},
                    created_at=dt.datetime.combine(day, dt.time(9, 0, 0)),
                ),
                ActionLogModel(
                    user_id=actor_99,
                    action_type="TaskAssigned",
                    entity_type="Task",
                    entity_id=task_1,
                    project_id=project_id,
                    board_id=board_id,
                    company_id=COMPANY_ID,
                    metadata_={"assignedTo": user_66},
                    created_at=dt.datetime.combine(day, dt.time(10, 0, 0)),
                ),
                ActionLogModel(
                    user_id=actor_99,
                    action_type="TaskCreated",
                    entity_type="Task",
                    entity_id=task_2,
                    project_id=project_id,
                    board_id=board_id,
                    company_id=COMPANY_ID,
                    metadata_={"column_id": COL_TODO, "assignedTo": user_77},
                    created_at=dt.datetime.combine(day, dt.time(11, 0, 0)),
                ),
            ],
        )
        await session.commit()

    redis_client = RedisClient(redis_url=settings.redis_url)
    await redis_client.connect()
    keys_to_invalidate = [
        f"analytics:summary:user:{user_55}:all:all",
        f"analytics:summary:user:{user_66}:all:all",
        f"analytics:summary:user:{user_77}:all:all",
        f"analytics:summary:user:{actor_99}:all:all",
        f"analytics:summary:project:{project_id}:all:all",
    ]
    unrelated_key = f"analytics:summary:user:{unrelated_user}:all:all"
    try:
        for key in (*keys_to_invalidate, unrelated_key):
            await redis_client.set_cache(key, {"stale": True}, ttl=120)

        service = RebuildService(engine, redis_client=redis_client, batch_size=2)
        result = await service.rebuild(project_id=project_id)

        assert result.status == "completed"
        assert result.cache_keys_invalidated >= len(keys_to_invalidate)
        for key in keys_to_invalidate:
            assert await redis_client.get_cache(key) is None
        assert await redis_client.get_cache(unrelated_key) == {"stale": True}
    finally:
        await redis_client.invalidate_cache(*keys_to_invalidate, unrelated_key)
        await redis_client.close()


@pytest.mark.asyncio
async def test_concurrent_rebuilds_do_not_exhaust_connection_pool(clean_db: None) -> None:
    """15 одновременных rebuild не исчерпывают пул и не падают с QueuePool TimeoutError."""
    day = dt.date(2026, 11, 10)
    async with async_session_factory() as session:
        session.add_all(
            [
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskCreated",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"column_id": COL_TODO, "assignedTo": USER_1},
                    created_at=dt.datetime.combine(day, dt.time(9, 0, 0)),
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskMovedToColumn",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"oldColumnId": COL_TODO, "newColumnId": COL_DONE},
                    created_at=dt.datetime.combine(day, dt.time(11, 0, 0)),
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="CommentAdded",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"commentId": 42},
                    created_at=dt.datetime.combine(day, dt.time(12, 0, 0)),
                ),
            ],
        )
        await session.commit()

    pool_engine = create_async_engine(
        settings.mysql_dsn,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=10,
        pool_timeout=2,
    )
    small_engine = create_async_engine(
        settings.mysql_dsn,
        pool_pre_ping=True,
        pool_size=2,
        max_overflow=0,
        pool_timeout=1,
    )
    try:
        # 1. 15 параллельных вызовов на независимых экземплярах RebuildService завершаются штатно.
        results = await asyncio.gather(
            *(
                RebuildService(pool_engine, batch_size=2, lock_timeout_seconds=60).rebuild()
                for _ in range(15)
            ),
        )
        assert len(results) == 15
        assert all(res.status == "completed" and res.processed_events == 3 for res in results)

        snap_concurrent = await _snapshot_derived_tables()
        await RebuildService(pool_engine, batch_size=2).rebuild()
        snap_single = await _snapshot_derived_tables()
        assert snap_concurrent == snap_single

        # 2. Если внешний процесс удерживает rb:global, конкурентные вызовы возвращают
        #    явный RebuildLockError, а не случайный SQLAlchemy QueuePool TimeoutError.
        async with pool_engine.connect() as external_conn:
            ac_conn = await external_conn.execution_options(isolation_level="AUTOCOMMIT")
            acquired = (await ac_conn.execute(text("SELECT GET_LOCK('rb:global', 0)"))).scalar_one()
            assert acquired == 1
            try:
                outcomes = await asyncio.gather(
                    *(
                        RebuildService(
                            small_engine,
                            batch_size=2,
                            lock_timeout_seconds=0.3,
                        ).rebuild()
                        for _ in range(15)
                    ),
                    return_exceptions=True,
                )
            finally:
                await ac_conn.execute(text("SELECT RELEASE_LOCK('rb:global')"))

        assert len(outcomes) == 15
        assert all(isinstance(exc, RebuildLockError) for exc in outcomes)
        assert not any(isinstance(exc, SQLAlchemyTimeoutError) for exc in outcomes)

        # После снятия внешнего лока сервис сразу продолжает работать штатно.
        recovered = await RebuildService(
            pool_engine,
            batch_size=2,
            lock_timeout_seconds=5,
        ).rebuild()
        assert recovered.status == "completed"
        assert recovered.processed_events == 3
    finally:
        await small_engine.dispose()
        await pool_engine.dispose()


@pytest.mark.asyncio
async def test_rebuild_replays_real_php_events_without_rollback(clean_db: None) -> None:
    """Реальные PHP-события проходят RebuildService без откатов, а участник берётся из metadata."""
    async with async_session_factory() as session:
        session.add_all(
            [
                ActionLogModel(
                    user_id=USER_1,
                    action_type="ProjectMemberAdded",
                    entity_type="Project",
                    entity_id=PROJECT_A,
                    project_id=PROJECT_A,
                    board_id=None,
                    company_id=COMPANY_ID,
                    metadata_={"user_id": USER_2, "role": "developer"},
                    created_at=dt.datetime(2026, 12, 6, 9, 0, 0),
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskCreated",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"column_id": COL_TODO, "assignedTo": None},
                    created_at=dt.datetime(2026, 12, 6, 10, 0, 0),
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="TaskAssigned",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"assignedTo": USER_2},
                    created_at=dt.datetime(2026, 12, 6, 10, 30, 0),
                ),
                ActionLogModel(
                    user_id=USER_2,
                    action_type="TaskMovedToColumn",
                    entity_type="Task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"oldColumnId": COL_TODO, "newColumnId": COL_PROGRESS},
                    created_at=dt.datetime(2026, 12, 6, 12, 0, 0),
                ),
            ],
        )
        await session.commit()

    res = await RebuildService(engine).rebuild()
    assert res.processed_events == 4
    assert res.skipped_events == 0
    assert res.dwell_time_records == 2
    assert res.task_load_records >= 1

    snap = await _snapshot_derived_tables()
    user2_all_time = {
        r[2]: int(r[3])
        for r in snap["analytics_summary"]
        if r[0] == "user" and r[1] == USER_2 and r[4] is None
    }
    user1_all_time = {
        r[2]: int(r[3])
        for r in snap["analytics_summary"]
        if r[0] == "user" and r[1] == USER_1 and r[4] is None
    }
    assert user2_all_time.get("active_projects_count") == 1
    assert user1_all_time.get("active_projects_count", 0) == 0


@pytest.mark.asyncio
async def test_rebuild_recovers_historical_task_created_assignee_and_respects_reassignments(
    clean_db: None,
) -> None:
    """Сохраняет нагрузку первого исполнителя старого TaskCreated до переназначения."""
    creator_id = USER_1
    user_a = USER_2
    user_b = 999503
    hist_reassigned_task = 995111
    hist_assigned_task = 995112
    hist_unassigned_reassigned_task = 995113
    modern_task = 995114

    day_1 = dt.date(2026, 11, 10)
    day_2 = dt.date(2026, 11, 11)
    day_3 = dt.date(2026, 11, 12)

    php_assignees: dict[int, int | None] = {
        hist_reassigned_task: user_a,
        hist_assigned_task: user_a,
        hist_unassigned_reassigned_task: None,
    }

    async def historical_php_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/board/{BOARD_A}/column":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": COL_TODO, "name": "To Do", "isFinal": False},
                        {"id": COL_DONE, "name": "Done", "isFinal": True},
                    ],
                },
            )
        if path == f"/project/{PROJECT_A}/board":
            return httpx.Response(200, json={"items": [{"id": BOARD_A, "projectId": PROJECT_A}]})
        if path == f"/project/{PROJECT_A}/member":
            return httpx.Response(200, json={"items": []})
        if path == "/task-priority":
            return httpx.Response(200, json={"items": []})
        if path == "/task":
            return httpx.Response(200, json={"items": []})
        if path.startswith("/task/"):
            tid_str = path.removeprefix("/task/")
            if tid_str.isdigit() and int(tid_str) in php_assignees:
                tid = int(tid_str)
                return httpx.Response(
                    200,
                    json={
                        "item": {
                            "id": tid,
                            "boardId": BOARD_A,
                            "columnId": COL_TODO,
                            "createdBy": creator_id,
                            "assignedTo": php_assignees[tid],
                        },
                    },
                )
        return httpx.Response(404)

    php_client = PHPClient(
        base_url="http://webserver",
        max_retries=1,
        retry_backoff=0.01,
        transport=httpx.MockTransport(historical_php_handler),
    )
    await php_client.connect()
    try:
        processor = build_default_event_processor(engine, php_client=php_client)

        async def _emit_and_process(
            *,
            actor_id: int,
            action_type: str,
            task_id: int,
            metadata: dict[str, Any],
            occurred_at: dt.datetime,
        ) -> int:
            async with async_session_factory() as session:
                log_row = ActionLogModel(
                    user_id=actor_id,
                    action_type=action_type,
                    entity_type="Task",
                    entity_id=task_id,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_=metadata,
                    created_at=occurred_at,
                )
                session.add(log_row)
                await session.commit()
                row_id = log_row.id

            await processor.process_event(
                {
                    "action_log_id": row_id,
                    "event_id": f"stream:{row_id}",
                    "event_type": action_type,
                    "entity_type": "Task",
                    "entity_id": task_id,
                    "user_id": actor_id,
                    "project_id": PROJECT_A,
                    "board_id": BOARD_A,
                    "company_id": COMPANY_ID,
                    "payload": metadata,
                    "occurred_at": occurred_at.isoformat(),
                },
            )
            return row_id

        # День 1: старый TaskCreated без assignedTo (исполнитель A), старый TaskCreated без
        # переназначения (исполнитель A) и старый TaskCreated без исполнителя.
        await _emit_and_process(
            actor_id=creator_id,
            action_type="TaskCreated",
            task_id=hist_reassigned_task,
            metadata={"column_id": COL_TODO},
            occurred_at=dt.datetime.combine(day_1, dt.time(9, 0, 0)),
        )
        await _emit_and_process(
            actor_id=creator_id,
            action_type="TaskCreated",
            task_id=hist_assigned_task,
            metadata={"column_id": COL_TODO},
            occurred_at=dt.datetime.combine(day_1, dt.time(10, 0, 0)),
        )
        await _emit_and_process(
            actor_id=creator_id,
            action_type="TaskCreated",
            task_id=hist_unassigned_reassigned_task,
            metadata={"column_id": COL_TODO},
            occurred_at=dt.datetime.combine(day_1, dt.time(11, 0, 0)),
        )

        # День 2: новая задача с явным assignedTo=user_a и её завершение.
        await _emit_and_process(
            actor_id=creator_id,
            action_type="TaskCreated",
            task_id=modern_task,
            metadata={"column_id": COL_TODO, "assignedTo": user_a},
            occurred_at=dt.datetime.combine(day_2, dt.time(9, 0, 0)),
        )
        await _emit_and_process(
            actor_id=user_a,
            action_type="TaskMovedToColumn",
            task_id=modern_task,
            metadata={"oldColumnId": COL_TODO, "newColumnId": COL_DONE},
            occurred_at=dt.datetime.combine(day_2, dt.time(12, 0, 0)),
        )

        # День 3 (через два дня): переназначение задачи A -> B и назначение пустой задачи -> B.
        php_assignees[hist_reassigned_task] = user_b
        await _emit_and_process(
            actor_id=creator_id,
            action_type="TaskAssigned",
            task_id=hist_reassigned_task,
            metadata={"assignedTo": user_b},
            occurred_at=dt.datetime.combine(day_3, dt.time(9, 0, 0)),
        )
        php_assignees[hist_unassigned_reassigned_task] = user_b
        await _emit_and_process(
            actor_id=creator_id,
            action_type="TaskAssigned",
            task_id=hist_unassigned_reassigned_task,
            metadata={"assignedTo": user_b},
            occurred_at=dt.datetime.combine(day_3, dt.time(10, 0, 0)),
        )

        snap_worker = await _snapshot_derived_tables()
        expected_user_a_load = [
            (user_a, None, day_1, 2, 2, 0),
            (user_a, None, day_2, 3, 2, 1),
            (user_a, None, day_3, 2, 1, 1),
            (user_a, PROJECT_A, day_1, 2, 2, 0),
            (user_a, PROJECT_A, day_2, 3, 2, 1),
            (user_a, PROJECT_A, day_3, 2, 1, 1),
        ]
        expected_user_b_load = [
            (user_b, None, day_3, 2, 2, 0),
            (user_b, PROJECT_A, day_3, 2, 2, 0),
        ]
        assert [r for r in snap_worker["user_task_load"] if r[0] == creator_id] == []
        assert [r for r in snap_worker["user_task_load"] if r[0] == user_a] == expected_user_a_load
        assert [r for r in snap_worker["user_task_load"] if r[0] == user_b] == expected_user_b_load

        service = RebuildService(engine, php_client=php_client, batch_size=2)
        res_full = await service.rebuild()
        assert res_full.status == "completed"
        assert res_full.processed_events == 7
        assert res_full.skipped_events == 0

        snap_full = await _snapshot_derived_tables()
        assert [r for r in snap_full["user_task_load"] if r[0] == creator_id] == []
        assert [r for r in snap_full["user_task_load"] if r[0] == user_a] == expected_user_a_load
        assert [r for r in snap_full["user_task_load"] if r[0] == user_b] == expected_user_b_load

        # Повторный полный, проектный и периодные пересчёты идемпотентно сохраняют нагрузку A и B.
        await service.rebuild()
        assert await _snapshot_derived_tables() == snap_full

        await service.rebuild(project_id=PROJECT_A)
        assert await _snapshot_derived_tables() == snap_full

        await service.rebuild(period_start=day_1, period_end=day_1)
        assert await _snapshot_derived_tables() == snap_full

        await service.rebuild(period_start=day_3, period_end=day_3)
        assert await _snapshot_derived_tables() == snap_full
    finally:
        await php_client.close()


@pytest.mark.asyncio
async def test_rebuild_preserves_or_rolls_back_on_historical_php_404_and_unknown_reassignment(
    clean_db: None,
) -> None:
    """Сохраняет данные при последующем PHP 404 и откатывает, если исполнитель неизвестен."""
    creator_id = USER_1
    executor_id = USER_2
    reassigned_id = 999503
    hist_task = 995121
    unknown_404_task = 995122
    unknown_reassigned_task = 995123

    day_1 = dt.date(2026, 11, 10)
    day_3 = dt.date(2026, 11, 12)
    return_404_for_hist_task = False

    async def php_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/board/{BOARD_A}/column":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": COL_TODO, "name": "To Do", "isFinal": False},
                        {"id": COL_DONE, "name": "Done", "isFinal": True},
                    ],
                },
            )
        if path == f"/project/{PROJECT_A}/board":
            return httpx.Response(200, json={"items": [{"id": BOARD_A, "projectId": PROJECT_A}]})
        if path == f"/project/{PROJECT_A}/member":
            return httpx.Response(200, json={"items": []})
        if path == "/task-priority":
            return httpx.Response(200, json={"items": []})
        if path == "/task":
            return httpx.Response(200, json={"items": []})
        if path == f"/task/{hist_task}" and not return_404_for_hist_task:
            return httpx.Response(
                200,
                json={
                    "item": {
                        "id": hist_task,
                        "boardId": BOARD_A,
                        "columnId": COL_TODO,
                        "createdBy": creator_id,
                        "assignedTo": executor_id,
                    },
                },
            )
        if path == f"/task/{unknown_reassigned_task}":
            return httpx.Response(
                200,
                json={
                    "item": {
                        "id": unknown_reassigned_task,
                        "boardId": BOARD_A,
                        "columnId": COL_TODO,
                        "createdBy": creator_id,
                        "assignedTo": reassigned_id,
                    },
                },
            )
        return httpx.Response(404)

    php_client = PHPClient(
        base_url="http://webserver",
        max_retries=1,
        retry_backoff=0.01,
        transport=httpx.MockTransport(php_handler),
    )
    redis_client = RedisClient(redis_url=settings.redis_url)
    await php_client.connect()
    await redis_client.connect()
    cache_key = f"analytics:summary:user:{executor_id}:all:all"
    try:
        # 1. Первый пересчёт проходит при доступной задаче в PHP API (200 OK).
        async with async_session_factory() as session:
            session.add(
                ActionLogModel(
                    user_id=creator_id,
                    action_type="TaskCreated",
                    entity_type="Task",
                    entity_id=hist_task,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"column_id": COL_TODO},
                    created_at=dt.datetime.combine(day_1, dt.time(9, 0, 0)),
                ),
            )
            await session.commit()

        service = RebuildService(
            engine,
            redis_client=redis_client,
            php_client=php_client,
            batch_size=2,
        )
        res_initial = await service.rebuild()
        assert res_initial.status == "completed"
        snap_initial = await _snapshot_derived_tables()
        assert snap_initial["user_task_load"] == [
            (executor_id, None, day_1, 1, 1, 0),
            (executor_id, PROJECT_A, day_1, 1, 1, 0),
        ]

        # 2. Теперь PHP API возвращает 404 на /task/{hist_task}: повторный rebuild сохраняет
        #    ранее вычисленную нагрузку исполнителя, не превращая 404 в отсутствие исполнителя.
        return_404_for_hist_task = True
        res_repeat_404 = await service.rebuild()
        assert res_repeat_404.status == "completed"
        snap_after_repeat_404 = await _snapshot_derived_tables()
        assert snap_after_repeat_404 == snap_initial

        # 3. Если в action_log есть старый TaskCreated без предварительного состояния в аналитике
        #    и PHP возвращает 404, пересчёт прерывается с откатом и не сбрасывает БД и кэш Redis.
        await redis_client.set_cache(cache_key, {"cached": True}, ttl=60)
        async with async_session_factory() as session:
            unprocessed_404 = ActionLogModel(
                user_id=creator_id,
                action_type="TaskCreated",
                entity_type="Task",
                entity_id=unknown_404_task,
                project_id=PROJECT_A,
                board_id=BOARD_A,
                company_id=COMPANY_ID,
                metadata_={"column_id": COL_TODO},
                created_at=dt.datetime.combine(day_1, dt.time(10, 0, 0)),
            )
            session.add(unprocessed_404)
            await session.commit()
            unprocessed_404_id = unprocessed_404.id

        with pytest.raises(PHPNotFoundError):
            await service.rebuild()

        assert await _snapshot_derived_tables() == snap_initial
        assert await redis_client.get_cache(cache_key) == {"cached": True}

        # 4. Если старый TaskCreated был переназначен, а исходного исполнителя невозможно
        #    достоверно восстановить из доступных данных, пересчёт откатывается без затирания БД.
        async with async_session_factory() as session:
            await session.execute(
                delete(ActionLogModel).where(ActionLogModel.id == unprocessed_404_id),
            )
            session.add_all(
                [
                    ActionLogModel(
                        user_id=creator_id,
                        action_type="TaskCreated",
                        entity_type="Task",
                        entity_id=unknown_reassigned_task,
                        project_id=PROJECT_A,
                        board_id=BOARD_A,
                        company_id=COMPANY_ID,
                        metadata_={"column_id": COL_TODO},
                        created_at=dt.datetime.combine(day_1, dt.time(11, 0, 0)),
                    ),
                    ActionLogModel(
                        user_id=creator_id,
                        action_type="TaskAssigned",
                        entity_type="Task",
                        entity_id=unknown_reassigned_task,
                        project_id=PROJECT_A,
                        board_id=BOARD_A,
                        company_id=COMPANY_ID,
                        metadata_={"assignedTo": reassigned_id},
                        created_at=dt.datetime.combine(day_3, dt.time(9, 0, 0)),
                    ),
                ],
            )
            await session.commit()

        with pytest.raises(RebuildDataError):
            await service.rebuild()

        assert await _snapshot_derived_tables() == snap_initial
        assert await redis_client.get_cache(cache_key) == {"cached": True}
    finally:
        await redis_client.invalidate_cache(cache_key)
        await redis_client.close()
        await php_client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("project_id", "board_id", "task_id", "user_id", "event_day", "final_column"),
    [
        (417_101, 417_102, 417_103, 417_104, dt.date(2026, 5, 14), False),
        (418_201, 418_202, 418_203, 418_204, dt.date(2026, 7, 23), True),
    ],
)
async def test_two_workers_replaying_php_move_do_not_duplicate_rows(
    clean_db: None,
    project_id: int,
    board_id: int,
    task_id: int,
    user_id: int,
    event_day: dt.date,
    final_column: bool,
) -> None:
    """Два воркера повторно получают одно PHP-событие перемещения без дублей."""

    class AckOnlyRedis:
        def __init__(self) -> None:
            self.acknowledged: list[str] = []

        async def ack_event(self, message_id: str) -> None:
            self.acknowledged.append(message_id)

    old_column_id, new_column_id = 71, 72
    created_at = dt.datetime.combine(event_day, dt.time(9, 0))
    moved_at = created_at + dt.timedelta(minutes=75)
    php_client = AsyncMock(spec=PHPClient)
    php_client.get_project_boards.return_value = [{"id": board_id, "projectId": project_id}]
    php_client.get_board_columns.return_value = [
        {"id": old_column_id, "name": "Doing", "isFinal": False},
        {"id": new_column_id, "name": "Done", "isFinal": final_column},
    ]
    php_client.get_project_columns.return_value = php_client.get_board_columns.return_value
    php_client.get_project_tasks_metadata.return_value = []
    php_client.get_project_members.return_value = []
    php_client.get_task.return_value = {"id": task_id, "boardId": board_id, "assignedTo": user_id}

    processor = build_default_event_processor(engine, php_client=php_client)
    await processor.process_event(
        {
            "event_id": f"qa-170-created-{task_id}",
            "event_type": "TaskCreated",
            "entity_type": "Task",
            "entity_id": task_id,
            "project_id": project_id,
            "board_id": board_id,
            "user_id": user_id,
            "payload": {"column_id": old_column_id, "assignedTo": user_id},
            "occurred_at": created_at.isoformat(),
        }
    )

    move = {
        "event_id": f"qa-170-moved-{task_id}",
        "event_type": "TaskMovedToColumn",
        "entity_type": "Task",
        "entity_id": task_id,
        "project_id": project_id,
        "board_id": board_id,
        "user_id": user_id,
        "payload": {"oldColumnId": old_column_id, "newColumnId": new_column_id},
        "occurred_at": moved_at.isoformat(),
    }
    redis_stub = AckOnlyRedis()
    workers = [
        AnalyticsWorker(
            redis_client=redis_stub,  # type: ignore[arg-type]
            event_processor=processor,
            consumer_name=f"qa-170-worker-{index}",
        )
        for index in (1, 2)
    ]
    deliveries = [
        StreamEvent(message_id=f"1700000000000-{index}", payload=move) for index in (1, 2)
    ]

    for _ in range(2):
        results = await asyncio.wait_for(
            asyncio.gather(
                *(
                    worker._process_and_ack(event)
                    for worker, event in zip(workers, deliveries, strict=True)
                ),
            ),
            timeout=30,
        )
        assert results == [True, True]

    async with async_session_factory() as session:
        dwell_rows = list(
            (
                await session.scalars(
                    select(TaskDwellTimeModel).where(TaskDwellTimeModel.task_id == task_id),
                )
            ).all(),
        )
        load_rows = list(
            (
                await session.scalars(
                    select(UserTaskLoadModel).where(
                        UserTaskLoadModel.user_id == user_id,
                        UserTaskLoadModel.date == event_day,
                    ),
                )
            ).all(),
        )

    assert len(dwell_rows) == 2
    assert len([row for row in dwell_rows if row.column_id == new_column_id]) == 1
    assert len([row for row in dwell_rows if row.column_id == old_column_id]) == 1
    assert (
        next(row for row in dwell_rows if row.column_id == old_column_id).dwell_seconds == 75 * 60
    )
    assert {
        (row.project_id, row.total_tasks, row.active_tasks, row.completed_tasks)
        for row in load_rows
    } == {
        (project_id, 1, 0 if final_column else 1, 1 if final_column else 0),
        (None, 1, 0 if final_column else 1, 1 if final_column else 0),
    }
    assert len(load_rows) == 2
    assert sorted(redis_stub.acknowledged) == sorted(
        [deliveries[0].message_id, deliveries[1].message_id] * 2
    )


@pytest.mark.asyncio
async def test_rebuild_rolls_back_db_and_redis_on_php_404_for_ktu_resources(
    clean_db: None,
) -> None:
    """PHP 404 по доскам, задачам, стикерам или участникам откатывает rebuild и сохраняет КТУ."""
    project_id = 99610
    board_id = 99620
    company_id = 99630
    user_done = 999611
    user_active = 999612
    user_zero = 999613
    task_done = 996101
    task_active = 996102
    col_todo = 610
    col_done = 612

    day = dt.date(2026, 8, 12)
    failing_resource: str | None = None

    async def php_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/board/{board_id}/column":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": col_todo, "name": "To Do", "isFinal": False},
                        {"id": col_done, "name": "Done", "isFinal": True},
                    ],
                },
            )
        if path == f"/project/{project_id}/board":
            if failing_resource == "boards":
                return httpx.Response(404, json={"error": "Not allowed"})
            return httpx.Response(
                200,
                json={"items": [{"id": board_id, "projectId": project_id}]},
            )
        if path == "/task-priority":
            return httpx.Response(200, json={"items": []})
        if path == "/task" and request.url.params.get("boardId") == str(board_id):
            if failing_resource == "tasks":
                return httpx.Response(404, json={"error": "Not found"})
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": task_done,
                            "boardId": board_id,
                            "columnId": col_done,
                            "assignedTo": user_done,
                            "createdAt": "2026-08-12 09:00:00",
                            "updatedAt": "2026-08-12 11:00:00",
                            "deletedAt": None,
                        },
                        {
                            "id": task_active,
                            "boardId": board_id,
                            "columnId": col_todo,
                            "assignedTo": user_active,
                            "createdAt": "2026-08-12 10:00:00",
                            "updatedAt": "2026-08-12 10:00:00",
                            "deletedAt": None,
                        },
                    ],
                },
            )
        if path == f"/task/{task_done}/sticker":
            if failing_resource == "stickers":
                return httpx.Response(404, json={"error": "Task not found"})
            return httpx.Response(
                200,
                json={"items": [{"id": 71, "name": "SP", "data": {"value": 7}}]},
            )
        if path == f"/task/{task_active}/sticker":
            return httpx.Response(
                200,
                json={"items": [{"id": 72, "name": "SP", "data": {"value": 3}}]},
            )
        if path == f"/project/{project_id}/member":
            if failing_resource == "members":
                return httpx.Response(404, json={"error": "Not allowed"})
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"projectId": project_id, "userId": user_done, "role": "owner"},
                        {"projectId": project_id, "userId": user_active, "role": "developer"},
                        {"projectId": project_id, "userId": user_zero, "role": "developer"},
                    ],
                },
            )
        return httpx.Response(404, json={"error": "Not found"})

    async with async_session_factory() as session:
        session.add_all(
            [
                ActionLogModel(
                    user_id=user_done,
                    action_type="TaskCreated",
                    entity_type="Task",
                    entity_id=task_done,
                    project_id=project_id,
                    board_id=board_id,
                    company_id=company_id,
                    metadata_={"column_id": col_todo, "assignedTo": user_done},
                    created_at=dt.datetime.combine(day, dt.time(9, 0, 0)),
                ),
                ActionLogModel(
                    user_id=user_done,
                    action_type="TaskMovedToColumn",
                    entity_type="Task",
                    entity_id=task_done,
                    project_id=project_id,
                    board_id=board_id,
                    company_id=company_id,
                    metadata_={"oldColumnId": col_todo, "newColumnId": col_done},
                    created_at=dt.datetime.combine(day, dt.time(11, 0, 0)),
                ),
                ActionLogModel(
                    user_id=user_active,
                    action_type="TaskCreated",
                    entity_type="Task",
                    entity_id=task_active,
                    project_id=project_id,
                    board_id=board_id,
                    company_id=company_id,
                    metadata_={"column_id": col_todo, "assignedTo": user_active},
                    created_at=dt.datetime.combine(day, dt.time(10, 0, 0)),
                ),
            ],
        )
        await session.commit()

    php_client = PHPClient(
        base_url="http://webserver",
        max_retries=1,
        retry_backoff=0.01,
        transport=httpx.MockTransport(php_handler),
    )
    redis_client = RedisClient(redis_url=settings.redis_url)
    await php_client.connect()
    await redis_client.connect()

    cache_keys = [
        f"analytics:ktu:project:{project_id}:2026-08-01:2026-08-31",
        f"analytics:summary:project:{project_id}:all:all",
        f"analytics:summary:user:{user_done}:all:all",
    ]
    try:
        service = RebuildService(
            engine,
            redis_client=redis_client,
            php_client=php_client,
            batch_size=2,
        )

        # 1. Базовый успешный пересчёт формирует КТУ по всем трём участникам.
        initial = await service.rebuild()
        assert initial.status == "completed"
        assert initial.ktu_records == 3

        baseline = await _snapshot_derived_tables()
        ktu_by_user = {r[0]: (r[4], r[5], r[6]) for r in baseline["ktu_records"]}
        assert ktu_by_user == {
            user_done: (Decimal("7.00"), Decimal("10.00"), Decimal("70.00")),
            user_active: (Decimal("0.00"), Decimal("10.00"), Decimal("0.00")),
            user_zero: (Decimal("0.00"), Decimal("10.00"), Decimal("0.00")),
        }

        for key in cache_keys:
            await redis_client.set_cache(key, {"preserved": key}, ttl=120)

        # 2. PHP 404 по любому из ресурсов (доски, задачи, стикеры, участники) откатывает
        #    как полный, так и проектный пересчёт, сохраняя БД и кэш Redis.
        for resource_kind in ("boards", "tasks", "stickers", "members"):
            failing_resource = resource_kind

            with pytest.raises(PHPNotFoundError):
                await service.rebuild()
            assert await _snapshot_derived_tables() == baseline
            for key in cache_keys:
                assert await redis_client.get_cache(key) == {"preserved": key}

            with pytest.raises(PHPNotFoundError):
                await service.rebuild(project_id=project_id)
            assert await _snapshot_derived_tables() == baseline
            for key in cache_keys:
                assert await redis_client.get_cache(key) == {"preserved": key}

        # 3. После восстановления PHP API пересчёт завершается успешно и сбрасывает кэш Redis.
        failing_resource = None
        recovered = await service.rebuild()
        assert recovered.status == "completed"
        assert recovered.ktu_records == 3
        assert await _snapshot_derived_tables() == baseline
        for key in cache_keys:
            assert await redis_client.get_cache(key) is None
    finally:
        await redis_client.invalidate_cache(*cache_keys)
        await redis_client.close()
        await php_client.close()


@pytest.mark.asyncio
async def test_partial_rebuild_ignores_unavailable_php_task_outside_selected_period(
    clean_db: None,
) -> None:
    """Частичный пересчёт дня не падает из-за PHP 503 по исторической задаче следующего дня."""
    project_id = 99650
    board_id = 99660
    company_id = 99670
    creator_id = 999651
    user_a = 999652
    user_b = 999653
    user_c = 999654
    col_todo = 650
    col_done = 652

    task_day1_plain = 996501
    task_day1_reassigned = 996502
    task_day1_unassigned = 996504
    task_day2_broken = 996503

    day_1 = dt.date(2026, 7, 14)
    day_2 = dt.date(2026, 7, 15)
    day_3 = dt.date(2026, 7, 16)

    php_assignees: dict[int, int | None] = {
        task_day1_plain: user_a,
        task_day1_reassigned: user_a,
        task_day1_unassigned: None,
        task_day2_broken: user_c,
    }
    failing_503_tasks: set[int] = set()
    not_found_404_tasks: set[int] = set()
    requested_task_ids: list[int] = []

    async def php_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/board/{board_id}/column":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": col_todo, "name": "To Do", "isFinal": False},
                        {"id": col_done, "name": "Done", "isFinal": True},
                    ],
                },
            )
        if path == f"/project/{project_id}/board":
            return httpx.Response(
                200,
                json={"items": [{"id": board_id, "projectId": project_id}]},
            )
        if path == f"/project/{project_id}/member":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"projectId": project_id, "userId": user_a, "role": "developer"},
                        {"projectId": project_id, "userId": user_b, "role": "developer"},
                        {"projectId": project_id, "userId": user_c, "role": "developer"},
                    ],
                },
            )
        if path == "/task-priority":
            return httpx.Response(200, json={"items": []})
        if path == "/task" and request.url.params.get("boardId") == str(board_id):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": task_day1_plain,
                            "boardId": board_id,
                            "columnId": col_done,
                            "assignedTo": user_a,
                            "createdAt": "2026-07-14 09:00:00",
                            "updatedAt": "2026-07-14 11:00:00",
                            "deletedAt": None,
                        },
                    ],
                },
            )
        if path == f"/task/{task_day1_plain}/sticker":
            return httpx.Response(
                200,
                json={"items": [{"id": 81, "name": "SP", "data": {"value": 5}}]},
            )
        if path.startswith("/task/"):
            tid_str = path.removeprefix("/task/")
            if tid_str.isdigit():
                tid = int(tid_str)
                requested_task_ids.append(tid)
                if tid in failing_503_tasks:
                    return httpx.Response(503, json={"error": "Service Unavailable"})
                if tid in not_found_404_tasks:
                    return httpx.Response(404, json={"error": "Not found"})
                if tid in php_assignees:
                    return httpx.Response(
                        200,
                        json={
                            "item": {
                                "id": tid,
                                "boardId": board_id,
                                "columnId": col_todo,
                                "createdBy": creator_id,
                                "assignedTo": php_assignees[tid],
                            },
                        },
                    )
        return httpx.Response(404, json={"error": "Not found"})

    php_client = PHPClient(
        base_url="http://webserver",
        max_retries=1,
        retry_backoff=0.01,
        transport=httpx.MockTransport(php_handler),
    )
    redis_client = RedisClient(redis_url=settings.redis_url)
    await php_client.connect()
    await redis_client.connect()

    cache_key = f"analytics:summary:project:{project_id}:all:all"
    try:
        processor = build_default_event_processor(engine, php_client=php_client)

        async def _emit(
            *,
            actor_id: int,
            action_type: str,
            task_id: int,
            metadata: dict[str, Any],
            occurred_at: dt.datetime,
        ) -> None:
            async with async_session_factory() as session:
                log_row = ActionLogModel(
                    user_id=actor_id,
                    action_type=action_type,
                    entity_type="Task",
                    entity_id=task_id,
                    project_id=project_id,
                    board_id=board_id,
                    company_id=company_id,
                    metadata_=metadata,
                    created_at=occurred_at,
                )
                session.add(log_row)
                await session.commit()
                row_id = log_row.id

            await processor.process_event(
                {
                    "action_log_id": row_id,
                    "event_id": f"stream:{row_id}",
                    "event_type": action_type,
                    "entity_type": "Task",
                    "entity_id": task_id,
                    "user_id": actor_id,
                    "project_id": project_id,
                    "board_id": board_id,
                    "company_id": company_id,
                    "payload": metadata,
                    "occurred_at": occurred_at.isoformat(),
                },
            )

        # 1. Базовый случай: на day_1 есть обычная историческая задача без переназначения,
        #    а на day_2 (следующий день) — посторонняя историческая задача с PHP 503.
        await _emit(
            actor_id=creator_id,
            action_type="TaskCreated",
            task_id=task_day1_plain,
            metadata={"column_id": col_todo},
            occurred_at=dt.datetime.combine(day_1, dt.time(9, 0, 0)),
        )
        await _emit(
            actor_id=user_a,
            action_type="TaskMovedToColumn",
            task_id=task_day1_plain,
            metadata={"oldColumnId": col_todo, "newColumnId": col_done},
            occurred_at=dt.datetime.combine(day_1, dt.time(11, 0, 0)),
        )
        await _emit(
            actor_id=creator_id,
            action_type="TaskCreated",
            task_id=task_day2_broken,
            metadata={"column_id": col_todo},
            occurred_at=dt.datetime.combine(day_2, dt.time(9, 0, 0)),
        )

        service = RebuildService(
            engine,
            redis_client=redis_client,
            php_client=php_client,
            batch_size=2,
        )
        initial_direct = await service.rebuild()
        assert initial_direct.status == "completed"
        baseline_direct = await _snapshot_derived_tables()

        failing_503_tasks.add(task_day2_broken)
        requested_task_ids.clear()
        res_direct = await service.rebuild(period_start=day_1, period_end=day_1)
        assert res_direct.status == "completed"
        assert res_direct.processed_events == 2
        assert task_day2_broken not in requested_task_ids
        assert await _snapshot_derived_tables() == baseline_direct

        # 2. Случай с solver: добавляем на day_1 переназначенную на day_3 задачу (user_a -> user_b)
        #    и задачу без исполнителя. При PHP 503 для задачи day_2 пересчёт day_1 проходит успешно.
        failing_503_tasks.clear()
        await _emit(
            actor_id=creator_id,
            action_type="TaskCreated",
            task_id=task_day1_reassigned,
            metadata={"column_id": col_todo},
            occurred_at=dt.datetime.combine(day_1, dt.time(12, 0, 0)),
        )
        await _emit(
            actor_id=creator_id,
            action_type="TaskCreated",
            task_id=task_day1_unassigned,
            metadata={"column_id": col_todo},
            occurred_at=dt.datetime.combine(day_1, dt.time(13, 0, 0)),
        )
        php_assignees[task_day1_reassigned] = user_b
        await _emit(
            actor_id=creator_id,
            action_type="TaskAssigned",
            task_id=task_day1_reassigned,
            metadata={"assignedTo": user_b},
            occurred_at=dt.datetime.combine(day_3, dt.time(10, 0, 0)),
        )

        full_ok = await service.rebuild()
        assert full_ok.status == "completed"
        baseline = await _snapshot_derived_tables()

        failing_503_tasks.add(task_day2_broken)
        requested_task_ids.clear()
        res_day1 = await service.rebuild(period_start=day_1, period_end=day_1)
        assert res_day1.status == "completed"
        assert res_day1.processed_events == 4
        assert task_day2_broken not in requested_task_ids
        assert await _snapshot_derived_tables() == baseline

        # Также проверяем комбинацию с project_id.
        requested_task_ids.clear()
        res_day1_proj = await service.rebuild(
            project_id=project_id,
            period_start=day_1,
            period_end=day_1,
        )
        assert res_day1_proj.status == "completed"
        assert task_day2_broken not in requested_task_ids
        assert await _snapshot_derived_tables() == baseline

        # 3. Случай расширения окна зависимостей до day_3: на day_1 две неоднозначные задачи
        #    (reassigned + unassigned с 404 и без task_state.assignee_id), а на day_2 посторонняя
        #    задача без task_state.assignee_id отдаёт PHP 503 — пересчёт day_1 всё равно успешен.
        not_found_404_tasks.add(task_day1_unassigned)
        async with async_session_factory() as session:
            await session.execute(
                delete(AnalyticsSummaryModel).where(
                    AnalyticsSummaryModel.scope_type == "system",
                    AnalyticsSummaryModel.scope_id.in_([task_day1_unassigned, task_day2_broken]),
                    AnalyticsSummaryModel.metric_key == "task_state.assignee_id",
                    AnalyticsSummaryModel.period_start == dt.date(1970, 1, 3),
                ),
            )
            await session.commit()

        res_expanded = await service.rebuild(period_start=day_1, period_end=day_1)
        assert res_expanded.status == "completed"
        assert await _snapshot_derived_tables() == baseline
        not_found_404_tasks.clear()

        # 4. Контрольная проверка: при PHP 503 по задаче САМОГО выбранного дня (day_1)
        #    пересчёт прерывается с откатом, сохраняя БД и кэш Redis.
        await redis_client.set_cache(cache_key, {"cached": "day1"}, ttl=120)
        failing_503_tasks.add(task_day1_plain)
        with pytest.raises(PHPClientError):
            await service.rebuild(period_start=day_1, period_end=day_1)
        assert await _snapshot_derived_tables() == baseline
        assert await redis_client.get_cache(cache_key) == {"cached": "day1"}
    finally:
        await redis_client.invalidate_cache(cache_key)
        await redis_client.close()
        await php_client.close()
