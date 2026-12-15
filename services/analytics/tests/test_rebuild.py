from __future__ import annotations

import asyncio
import datetime as dt
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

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
from app.infrastructure.php_client import PHPClient
from app.infrastructure.redis_client import RedisClient, RedisUnavailableError, StreamEvent
from app.infrastructure.repositories import (
    ActionLogRepository,
    AnalyticsSummaryRepository,
    KtuRepository,
    TaskDwellTimeRepository,
    UserTaskLoadRepository,
)
from app.orchestration.event_processor import build_default_event_processor
from app.orchestration.rebuild_service import RebuildLockError, RebuildService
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
                        TaskDwellTimeModel.column_id.asc(),
                        TaskDwellTimeModel.entered_at.asc(),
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
                        KtuRecordModel.user_id.asc(),
                        KtuRecordModel.period_start.asc(),
                        KtuRecordModel.period_end.asc(),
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
                        AnalyticsSummaryModel.metric_key.asc(),
                        AnalyticsSummaryModel.period_start.asc(),
                        AnalyticsSummaryModel.period_end.asc(),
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
            (r.user_id, r.project_id, r.date, r.total_tasks, r.active_tasks, r.completed_tasks)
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
                r.calculated_at,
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
        ],
    }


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
                    action_type="task.moved",
                    entity_type="task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={
                        "oldColumnId": COL_PROGRESS,
                        "newColumnId": COL_DONE,
                        "isFinal": True,
                    },
                    created_at=t_nov_12,
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="task.created",
                    entity_type="task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"columnId": COL_TODO, "assigneeId": USER_1, "storyPoints": 5},
                    created_at=t_nov_09,
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="task.moved",
                    entity_type="task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={
                        "oldColumnId": COL_TODO,
                        "newColumnId": COL_PROGRESS,
                        "isFinal": False,
                    },
                    created_at=t_nov_10,
                ),
                ActionLogModel(
                    user_id=USER_2,
                    action_type="task.created",
                    entity_type="task",
                    entity_id=TASK_A2,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"columnId": COL_TODO, "assigneeId": USER_2},
                    created_at=t_nov_11,
                ),
                ActionLogModel(
                    user_id=USER_2,
                    action_type="sticker.attached",
                    entity_type="task",
                    entity_id=TASK_A2,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"name": "SP", "data": {"value": 5}},
                    created_at=t_nov_13,
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="comment.added",
                    entity_type="task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"commentId": 42},
                    created_at=t_nov_13,
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="task.created",
                    entity_type="task",
                    entity_id=TASK_B1,
                    project_id=PROJECT_B,
                    board_id=BOARD_B,
                    company_id=COMPANY_ID,
                    metadata_={"columnId": COL_TODO, "assigneeId": USER_1, "complexity": 4},
                    created_at=t_oct_09,
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="task.completed",
                    entity_type="task",
                    entity_id=TASK_B1,
                    project_id=PROJECT_B,
                    board_id=BOARD_B,
                    company_id=COMPANY_ID,
                    metadata_={"assigneeId": USER_1},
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
    service = RebuildService(engine, batch_size=2)

    first = await service.rebuild()
    assert first.status == "completed"
    assert first.processed_events == 8
    assert first.batches_processed == 4
    assert first.skipped_events == 0
    assert first.dwell_time_records > 0
    assert first.task_load_records > 0
    assert first.ktu_records > 0
    assert first.summary_records > 0

    snapshot_first = await _snapshot_derived_tables()

    dwell_a1 = [r for r in snapshot_first["dwell_time"] if r[0] == TASK_A1]
    assert [(r[1], r[6]) for r in dwell_a1] == [
        (COL_TODO, 3600),
        (COL_PROGRESS, 7200),
        (COL_DONE, None),
    ]

    dwell_b1 = [r for r in snapshot_first["dwell_time"] if r[0] == TASK_B1]
    assert [(r[1], r[6]) for r in dwell_b1] == [(COL_TODO, 3600)]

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


@pytest.mark.asyncio
async def test_filtered_rebuild_by_project_is_idempotent_and_preserves_other_projects(
    clean_db: None,
) -> None:
    """rebuild(project_id) сохраняет carry-forward нагрузку и синхронизирует сводки."""
    await _seed_two_projects_action_log()
    service = RebuildService(engine, batch_size=3)

    await service.rebuild()
    baseline = await _snapshot_derived_tables()

    nov_day = dt.date(2026, 11, 10)
    user1_nov_total = [
        r for r in baseline["user_task_load"] if r[0] == USER_1 and r[1] is None and r[2] == nov_day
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
                action_type="comment.added",
                entity_type="task",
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
                action_type="comment.added",
                entity_type="task",
                entity_id=TASK_B1,
                project_id=PROJECT_B,
                board_id=BOARD_B,
                company_id=COMPANY_ID,
                metadata_={"commentId": 77},
                created_at=dt.datetime(2026, 11, 10, 15, 0, 0),
            ),
        )
        await session.commit()

    service = RebuildService(engine, batch_size=2)
    await service.rebuild()

    async with async_session_factory() as session:
        session.add(
            ActionLogModel(
                user_id=USER_2,
                action_type="comment.added",
                entity_type="task",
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


@pytest.mark.asyncio
async def test_filtered_rebuild_by_period_is_idempotent_and_preserves_other_dates(
    clean_db: None,
) -> None:
    """Фильтрованный rebuild по периоду полностью совпадает с полным и идемпотентен."""
    await _seed_two_projects_action_log()
    service = RebuildService(engine, batch_size=2)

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
                action_type="task.reopened",
                entity_type="task",
                entity_id=TASK_B1,
                project_id=PROJECT_B,
                board_id=BOARD_B,
                company_id=COMPANY_ID,
                metadata_={},
                created_at=dt.datetime(2026, 11, 10, 14, 0, 0),
            ),
        )
        await session.commit()

    service = RebuildService(engine, batch_size=2)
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


@pytest.mark.asyncio
async def test_rebuild_ktu_via_php_client_and_fallback_on_error(clean_db: None) -> None:
    """Использует PHPClient для колонок/КТУ и откатывается на action_log при ошибке PHP."""
    day = dt.date(2026, 11, 10)
    async with async_session_factory() as session:
        session.add_all(
            [
                ActionLogModel(
                    user_id=USER_1,
                    action_type="task.created",
                    entity_type="task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"columnId": COL_TODO, "assigneeId": USER_1, "storyPoints": 3},
                    created_at=dt.datetime.combine(day, dt.time(9, 0, 0)),
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="task.moved",
                    entity_type="task",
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

    async def ok_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/board/{BOARD_A}/column":
            return httpx.Response(
                200,
                json=[
                    {"id": COL_TODO, "name": "To Do", "isFinal": False},
                    {"id": COL_DONE, "name": "Done", "isFinal": True},
                ],
            )
        if request.url.path == f"/project/{PROJECT_A}/board":
            return httpx.Response(200, json={"items": [{"id": BOARD_A, "projectId": PROJECT_A}]})
        if request.url.path == "/task-priority":
            return httpx.Response(200, json={"items": []})
        if request.url.path == "/task":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": TASK_A1,
                            "boardId": BOARD_A,
                            "columnId": COL_DONE,
                            "assignedTo": USER_1,
                            "createdAt": "2026-11-10T09:00:00Z",
                            "completedAt": "2026-11-10T11:00:00Z",
                        },
                    ],
                },
            )
        if request.url.path == f"/task/{TASK_A1}/sticker":
            return httpx.Response(
                200,
                json={"items": [{"id": 1, "name": "SP", "data": {"value": 8}}]},
            )
        return httpx.Response(404)

    php_ok = PHPClient(
        base_url="http://webserver",
        retry_backoff=0.01,
        transport=httpx.MockTransport(ok_handler),
    )
    await php_ok.connect()
    try:
        res_php = await RebuildService(engine, php_client=php_ok).rebuild(project_id=PROJECT_A)
        assert res_php.ktu_records == 1
        snap_php = await _snapshot_derived_tables()
        assert snap_php["ktu_records"][0][4] == Decimal("8.00")
        assert snap_php["ktu_records"][0][6] == Decimal("100.00")
    finally:
        await php_ok.close()

    php_503_calls = 0

    async def failing_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal php_503_calls
        php_503_calls += 1
        return httpx.Response(503, json={"error": "down"})

    php_broken = PHPClient(
        base_url="http://webserver",
        max_retries=1,
        retry_backoff=0.01,
        transport=httpx.MockTransport(failing_handler),
    )
    await php_broken.connect()
    try:
        res_fallback = await RebuildService(engine, php_client=php_broken).rebuild(
            project_id=PROJECT_A,
        )
        assert php_503_calls >= 1
        assert res_fallback.status == "completed"
        assert res_fallback.processed_events == 2
    finally:
        await php_broken.close()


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
            {"event_type": "task_created", "task_id": TASK_A1},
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
    service = RebuildService(engine, batch_size=2)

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
        session.add(
            ActionLogModel(
                user_id=USER_1,
                action_type="task.created",
                entity_type="task",
                entity_id=TASK_A1,
                project_id=PROJECT_A,
                board_id=BOARD_A,
                company_id=COMPANY_ID,
                metadata_={"columnId": COL_TODO, "assigneeId": "not-an-int"},
                created_at=dt.datetime(2026, 11, 10, 9, 0, 0),
            ),
        )
        await session.commit()

    result = await service.rebuild()
    assert result.status == "completed"
    assert result.processed_events == 0
    assert result.skipped_events == 1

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
    service = RebuildService(engine, batch_size=2)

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


@pytest.mark.asyncio
async def test_task_moved_without_was_final_syncs_task_load_and_summary(clean_db: None) -> None:
    """task.moved без wasFinal и без PHPClient синхронно обновляет task_load и summary."""
    day = dt.date(2026, 11, 10)
    col_done_2 = 13
    async with async_session_factory() as session:
        session.add_all(
            [
                ActionLogModel(
                    user_id=USER_1,
                    action_type="task.created",
                    entity_type="task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"columnId": COL_TODO, "assigneeId": USER_1},
                    created_at=dt.datetime.combine(day, dt.time(9, 0, 0)),
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="task.moved",
                    entity_type="task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"oldColumnId": COL_TODO, "newColumnId": COL_DONE, "isFinal": True},
                    created_at=dt.datetime.combine(day, dt.time(10, 0, 0)),
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="task.moved",
                    entity_type="task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"oldColumnId": COL_DONE, "newColumnId": col_done_2, "isFinal": True},
                    created_at=dt.datetime.combine(day, dt.time(11, 0, 0)),
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="task.moved",
                    entity_type="task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={
                        "oldColumnId": col_done_2,
                        "newColumnId": COL_PROGRESS,
                        "isFinal": False,
                    },
                    created_at=dt.datetime.combine(day, dt.time(12, 0, 0)),
                ),
            ],
        )
        await session.commit()

    await RebuildService(engine).rebuild()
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
    """rebuild(token=...) пробрасывает токен в TaskLoadCalculator для запросов к PHP API."""
    day = dt.date(2026, 11, 10)
    async with async_session_factory() as session:
        session.add_all(
            [
                ActionLogModel(
                    user_id=USER_1,
                    action_type="project.member_added",
                    entity_type="project",
                    entity_id=PROJECT_A,
                    project_id=PROJECT_A,
                    board_id=None,
                    company_id=COMPANY_ID,
                    metadata_={"memberUserId": USER_1},
                    created_at=dt.datetime.combine(day, dt.time(9, 0, 0)),
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="company.member_added",
                    entity_type="company",
                    entity_id=COMPANY_ID,
                    project_id=None,
                    board_id=None,
                    company_id=COMPANY_ID,
                    metadata_={"memberUserId": USER_1, "roleId": 77},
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
        if request.url.path == "/roles/77":
            return httpx.Response(200, json={"item": {"id": 77, "name": "manager"}})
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
    service = RebuildService(engine)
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
        await session.execute(delete(ActionLogModel).where(ActionLogModel.project_id == PROJECT_A))
        await session.commit()

    await service.rebuild(project_id=PROJECT_A)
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
                    action_type="task.created",
                    entity_type="task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"columnId": COL_TODO, "assigneeId": USER_1},
                    created_at=dt.datetime(2026, 11, 1, 9, 0, 0),
                ),
                ActionLogModel(
                    user_id=USER_2,
                    action_type="task.created",
                    entity_type="task",
                    entity_id=TASK_B1,
                    project_id=PROJECT_B,
                    board_id=BOARD_B,
                    company_id=COMPANY_ID,
                    metadata_={"columnId": COL_TODO, "assigneeId": USER_2},
                    created_at=dt.datetime(2026, 11, 5, 9, 0, 0),
                ),
                ActionLogModel(
                    user_id=USER_2,
                    action_type="task.completed",
                    entity_type="task",
                    entity_id=TASK_B1,
                    project_id=PROJECT_B,
                    board_id=BOARD_B,
                    company_id=COMPANY_ID,
                    metadata_={"assigneeId": USER_2},
                    created_at=dt.datetime(2026, 11, 10, 9, 0, 0),
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="comment.added",
                    entity_type="task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"commentId": 10},
                    created_at=dt.datetime(2026, 11, 20, 10, 0, 0),
                ),
                ActionLogModel(
                    user_id=USER_2,
                    action_type="task.reopened",
                    entity_type="task",
                    entity_id=TASK_B1,
                    project_id=PROJECT_B,
                    board_id=BOARD_B,
                    company_id=COMPANY_ID,
                    metadata_={},
                    created_at=dt.datetime(2026, 11, 20, 12, 0, 0),
                ),
            ],
        )
        await session.commit()

    service = RebuildService(engine, batch_size=2)
    await service.rebuild()
    baseline = await _snapshot_derived_tables()

    await service.rebuild(project_id=PROJECT_A)
    snap_after = await _snapshot_derived_tables()
    assert snap_after == baseline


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
    task_completed_after = 995104

    async with async_session_factory() as session:
        session.add_all(
            [
                # Сценарий из ревью: Jan 1 -> Jan 5 (col 11) -> Jan 10 (col 12), + no-op на Jan 8.
                ActionLogModel(
                    user_id=USER_1,
                    action_type="task.created",
                    entity_type="task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"columnId": COL_TODO, "assigneeId": USER_1},
                    created_at=t_jan01,
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="task.moved",
                    entity_type="task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"oldColumnId": COL_TODO, "newColumnId": COL_PROGRESS},
                    created_at=t_jan05,
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="task.moved",
                    entity_type="task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"oldColumnId": COL_PROGRESS, "newColumnId": COL_PROGRESS},
                    created_at=t_jan08,
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="task.moved",
                    entity_type="task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={
                        "oldColumnId": COL_PROGRESS,
                        "newColumnId": COL_DONE,
                        "isFinal": True,
                    },
                    created_at=t_jan10,
                ),
                # Сценарий возврата в ту же колонку 10 после period_end (остаётся открытой).
                ActionLogModel(
                    user_id=USER_1,
                    action_type="task.created",
                    entity_type="task",
                    entity_id=task_revisit,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"columnId": COL_TODO, "assigneeId": USER_1},
                    created_at=t_jan01,
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="task.moved",
                    entity_type="task",
                    entity_id=task_revisit,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"oldColumnId": COL_TODO, "newColumnId": COL_PROGRESS},
                    created_at=t_jan05,
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="task.moved",
                    entity_type="task",
                    entity_id=task_revisit,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"oldColumnId": COL_PROGRESS, "newColumnId": COL_TODO},
                    created_at=t_jan10,
                ),
                # Сценарий закрытия через task.completed после period_end.
                ActionLogModel(
                    user_id=USER_1,
                    action_type="task.created",
                    entity_type="task",
                    entity_id=task_completed_after,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"columnId": COL_TODO, "assigneeId": USER_1},
                    created_at=t_jan01,
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="task.moved",
                    entity_type="task",
                    entity_id=task_completed_after,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"oldColumnId": COL_TODO, "newColumnId": COL_PROGRESS},
                    created_at=t_jan05,
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="task.completed",
                    entity_type="task",
                    entity_id=task_completed_after,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"assigneeId": USER_1},
                    created_at=t_jan10,
                ),
            ],
        )
        await session.commit()

    service = RebuildService(engine, batch_size=2)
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

    for tid in (TASK_A1, task_revisit, task_completed_after):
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


@pytest.mark.asyncio
async def test_project_rebuild_matches_full_rebuild_for_reassigned_projectless_task(
    clean_db: None,
) -> None:
    """rebuild(project_id) точно восстанавливает общий task-load при переназначении без проекта."""
    project_id = 701
    board_id = 711
    user_55 = 55
    user_66 = 66
    actor_99 = 99
    projectless_task_1 = 701001
    projectless_task_2 = 701002
    proj_task_1 = 701101
    proj_task_2 = 701102
    proj_task_3 = 701103

    jan_1 = dt.date(2026, 1, 1)
    jan_2 = dt.date(2026, 1, 2)

    async with async_session_factory() as session:
        session.add_all(
            [
                # Задача без проекта 1: создана для 55, переназначена на 66 актором 99.
                ActionLogModel(
                    user_id=user_55,
                    action_type="task.created",
                    entity_type="task",
                    entity_id=projectless_task_1,
                    project_id=None,
                    board_id=None,
                    company_id=COMPANY_ID,
                    metadata_={"assigneeId": user_55},
                    created_at=dt.datetime.combine(jan_1, dt.time(9, 0, 0)),
                ),
                ActionLogModel(
                    user_id=actor_99,
                    action_type="task.assigned",
                    entity_type="task",
                    entity_id=projectless_task_1,
                    project_id=None,
                    board_id=None,
                    company_id=COMPANY_ID,
                    metadata_={"oldAssigneeId": user_55, "newAssigneeId": user_66},
                    created_at=dt.datetime.combine(jan_2, dt.time(9, 0, 0)),
                ),
                # Задача без проекта 2: создана актором 99 на 55, переназначена без oldAssigneeId
                # и завершена актором 99 (проверяет восстановление по полной истории задачи).
                ActionLogModel(
                    user_id=actor_99,
                    action_type="task.created",
                    entity_type="task",
                    entity_id=projectless_task_2,
                    project_id=None,
                    board_id=None,
                    company_id=COMPANY_ID,
                    metadata_={"assigneeId": user_55},
                    created_at=dt.datetime.combine(jan_1, dt.time(10, 0, 0)),
                ),
                ActionLogModel(
                    user_id=actor_99,
                    action_type="task.assigned",
                    entity_type="task",
                    entity_id=projectless_task_2,
                    project_id=None,
                    board_id=None,
                    company_id=COMPANY_ID,
                    metadata_={"newAssigneeId": user_66},
                    created_at=dt.datetime.combine(jan_2, dt.time(9, 30, 0)),
                ),
                ActionLogModel(
                    user_id=actor_99,
                    action_type="task.completed",
                    entity_type="task",
                    entity_id=projectless_task_2,
                    project_id=None,
                    board_id=None,
                    company_id=COMPANY_ID,
                    metadata_={},
                    created_at=dt.datetime.combine(jan_2, dt.time(10, 0, 0)),
                ),
                # Проектные задачи в project_id=701 в тот же день.
                ActionLogModel(
                    user_id=user_55,
                    action_type="task.created",
                    entity_type="task",
                    entity_id=proj_task_1,
                    project_id=project_id,
                    board_id=board_id,
                    company_id=COMPANY_ID,
                    metadata_={"columnId": COL_TODO, "assigneeId": user_55},
                    created_at=dt.datetime.combine(jan_2, dt.time(11, 0, 0)),
                ),
                ActionLogModel(
                    user_id=user_55,
                    action_type="task.created",
                    entity_type="task",
                    entity_id=proj_task_2,
                    project_id=project_id,
                    board_id=board_id,
                    company_id=COMPANY_ID,
                    metadata_={"columnId": COL_TODO, "assigneeId": user_55},
                    created_at=dt.datetime.combine(jan_2, dt.time(12, 0, 0)),
                ),
                ActionLogModel(
                    user_id=user_66,
                    action_type="task.created",
                    entity_type="task",
                    entity_id=proj_task_3,
                    project_id=project_id,
                    board_id=board_id,
                    company_id=COMPANY_ID,
                    metadata_={"columnId": COL_TODO, "assigneeId": user_66},
                    created_at=dt.datetime.combine(jan_2, dt.time(13, 0, 0)),
                ),
            ],
        )
        await session.commit()

    service = RebuildService(engine, batch_size=2)
    await service.rebuild()
    full_snap = await _snapshot_derived_tables()

    user55_jan2_full = [
        r for r in full_snap["user_task_load"] if r[0] == user_55 and r[1] is None and r[2] == jan_2
    ]
    user66_jan2_full = [
        r for r in full_snap["user_task_load"] if r[0] == user_66 and r[1] is None and r[2] == jan_2
    ]
    assert user55_jan2_full == [(user_55, None, jan_2, 2, 2, 0)]
    assert user66_jan2_full == [(user_66, None, jan_2, 3, 2, 1)]

    await service.rebuild(project_id=project_id)
    proj_snap_1 = await _snapshot_derived_tables()

    await service.rebuild(project_id=project_id)
    proj_snap_2 = await _snapshot_derived_tables()

    assert proj_snap_1 == full_snap
    assert proj_snap_2 == full_snap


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
                    action_type="task.created",
                    entity_type="task",
                    entity_id=task_1,
                    project_id=project_id,
                    board_id=board_id,
                    company_id=COMPANY_ID,
                    metadata_={"columnId": COL_TODO, "assigneeId": user_55},
                    created_at=dt.datetime.combine(day, dt.time(9, 0, 0)),
                ),
                ActionLogModel(
                    user_id=actor_99,
                    action_type="task.assigned",
                    entity_type="task",
                    entity_id=task_1,
                    project_id=project_id,
                    board_id=board_id,
                    company_id=COMPANY_ID,
                    metadata_={"oldAssigneeId": user_55, "newAssigneeId": user_66},
                    created_at=dt.datetime.combine(day, dt.time(10, 0, 0)),
                ),
                ActionLogModel(
                    user_id=actor_99,
                    action_type="task.created",
                    entity_type="task",
                    entity_id=task_2,
                    project_id=project_id,
                    board_id=board_id,
                    company_id=COMPANY_ID,
                    metadata_={"columnId": COL_TODO, "assignedTo": user_77},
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
                    action_type="task.created",
                    entity_type="task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"columnId": COL_TODO, "assigneeId": USER_1, "storyPoints": 5},
                    created_at=dt.datetime.combine(day, dt.time(9, 0, 0)),
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="task.moved",
                    entity_type="task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={
                        "oldColumnId": COL_TODO,
                        "newColumnId": COL_DONE,
                        "isFinal": True,
                    },
                    created_at=dt.datetime.combine(day, dt.time(11, 0, 0)),
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="comment.added",
                    entity_type="task",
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
@pytest.mark.parametrize(
    (
        "project_id",
        "board_id",
        "task_id",
        "user_id",
        "event_day",
        "old_column_id",
        "new_column_id",
        "is_final",
    ),
    [
        (81201, 81202, 81203, 81204, dt.date(2026, 8, 17), None, 81220, False),
        (91211, 91212, 91213, 91214, dt.date(2026, 9, 23), None, 91220, False),
        (207121, 207122, 207123, 207124, dt.date(2026, 4, 19), 207125, 207126, True),
    ],
)
async def test_two_workers_replaying_one_move_do_not_duplicate_rows(
    clean_db: None,
    project_id: int,
    board_id: int,
    task_id: int,
    user_id: int,
    event_day: dt.date,
    old_column_id: int | None,
    new_column_id: int,
    is_final: bool,
) -> None:
    """Два воркера одновременно получают одно событие и не дублируют производные строки."""

    async def _ack(message_id: str) -> None:
        acknowledged.append(message_id)

    class AckOnlyRedis:
        async def ack_event(self, message_id: str) -> None:
            await _ack(message_id)

    created_at = dt.datetime.combine(event_day, dt.time(9, 0, 0))
    moved_at = dt.datetime.combine(event_day, dt.time(10, 15, 0))
    await build_default_event_processor(engine).process_event(
        {
            "event_id": f"qa-112-created-{task_id}",
            "event_type": "task_created",
            "task_id": task_id,
            "project_id": project_id,
            "board_id": board_id,
            "user_id": user_id,
            "assignee_id": user_id,
            "occurred_at": created_at.isoformat(),
        }
    )

    if old_column_id is not None:
        async with async_session_factory() as session:
            await TaskDwellTimeRepository(session).open_interval(
                task_id=task_id,
                column_id=old_column_id,
                project_id=project_id,
                board_id=board_id,
                entered_at=created_at,
                user_id=user_id,
            )

    payload = {
        "event_id": f"qa-112-moved-{task_id}",
        "event_type": "task_moved",
        "task_id": task_id,
        "project_id": project_id,
        "board_id": board_id,
        "new_column_id": new_column_id,
        "user_id": user_id,
        "assignee_id": user_id,
        "was_final": False,
        "is_final": is_final,
        "occurred_at": moved_at.isoformat(),
    }
    if old_column_id is not None:
        payload["old_column_id"] = old_column_id
    acknowledged: list[str] = []
    redis_stub = AckOnlyRedis()
    workers = [
        AnalyticsWorker(
            redis_client=redis_stub,  # type: ignore[arg-type]
            event_processor=build_default_event_processor(engine),
            consumer_name=f"qa-112-worker-{index}",
        )
        for index in (1, 2)
    ]
    deliveries = [
        StreamEvent(message_id=f"1700000000000-{index}", payload=payload) for index in (1, 2)
    ]

    for _ in range(2):
        results = await asyncio.wait_for(
            asyncio.gather(
                *(
                    worker._process_and_ack(event)
                    for worker, event in zip(workers, deliveries, strict=True)
                ),
            ),
            timeout=20.0,
        )
        assert results == [True, True]

        async with async_session_factory() as session:
            dwell_rows = list(
                (
                    await session.scalars(
                        select(TaskDwellTimeModel).where(
                            TaskDwellTimeModel.task_id == task_id,
                            TaskDwellTimeModel.column_id == new_column_id,
                        )
                    )
                ).all()
            )
            load_rows = list(
                (
                    await session.scalars(
                        select(UserTaskLoadModel).where(
                            UserTaskLoadModel.user_id == user_id,
                            UserTaskLoadModel.date == event_day,
                        )
                    )
                ).all()
            )

        assert len(dwell_rows) == 1
        assert dwell_rows[0].entered_at == moved_at
        assert dwell_rows[0].left_at is None
        if old_column_id is not None:
            async with async_session_factory() as session:
                old_rows = list(
                    (
                        await session.scalars(
                            select(TaskDwellTimeModel).where(
                                TaskDwellTimeModel.task_id == task_id,
                                TaskDwellTimeModel.column_id == old_column_id,
                            )
                        )
                    ).all()
                )
            assert len(old_rows) == 1
            assert old_rows[0].left_at == moved_at
            assert old_rows[0].dwell_seconds == 75 * 60
        assert {
            (row.project_id, row.total_tasks, row.active_tasks, row.completed_tasks)
            for row in load_rows
        } == {
            (project_id, 1, 0 if is_final else 1, 1 if is_final else 0),
            (None, 1, 0 if is_final else 1, 1 if is_final else 0),
        }
        assert len(load_rows) == 2

    assert sorted(acknowledged) == sorted([deliveries[0].message_id, deliveries[1].message_id] * 2)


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
                    metadata_={"column_id": COL_TODO},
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
async def test_rebuild_fallback_ktu_does_not_double_count_sp(clean_db: None) -> None:
    """Fallback-пересчёт КТУ не задваивает SP при sticker.attached с metadata.sp."""
    async with async_session_factory() as session:
        session.add_all(
            [
                ActionLogModel(
                    user_id=USER_1,
                    action_type="task.created",
                    entity_type="task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"columnId": COL_TODO, "assigneeId": USER_1, "storyPoints": 3},
                    created_at=dt.datetime(2026, 12, 6, 10, 0, 0),
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="sticker.attached",
                    entity_type="task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"sp": 5},
                    created_at=dt.datetime(2026, 12, 6, 11, 0, 0),
                ),
                ActionLogModel(
                    user_id=USER_1,
                    action_type="task.completed",
                    entity_type="task",
                    entity_id=TASK_A1,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"assigneeId": USER_1},
                    created_at=dt.datetime(2026, 12, 6, 12, 0, 0),
                ),
                ActionLogModel(
                    user_id=USER_2,
                    action_type="task.created",
                    entity_type="task",
                    entity_id=TASK_A2,
                    project_id=PROJECT_A,
                    board_id=BOARD_A,
                    company_id=COMPANY_ID,
                    metadata_={"columnId": COL_TODO, "assigneeId": USER_2, "storyPoints": 5},
                    created_at=dt.datetime(2026, 12, 6, 10, 0, 0),
                ),
            ],
        )
        await session.commit()

    res = await RebuildService(engine).rebuild()
    assert res.skipped_events == 0

    async with async_session_factory() as session:
        ktu_row = await session.scalar(
            select(KtuRecordModel).where(
                KtuRecordModel.project_id == PROJECT_A,
                KtuRecordModel.user_id == USER_1,
            ),
        )
    assert ktu_row is not None
    assert ktu_row.user_sp_sum == Decimal("5.00")
    assert ktu_row.total_sp_sum == Decimal("10.00")
    assert ktu_row.ktu_value == Decimal("50.00")
