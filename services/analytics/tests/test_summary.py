from __future__ import annotations

import asyncio
import datetime as dt
import os
import uuid
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.routers.boards import fetch_board_summary
from app.api.routers.companies import fetch_company_summary
from app.api.routers.projects import fetch_project_summary
from app.api.routers.system import fetch_system_summary
from app.calculators.summary import (
    _SUMMARY_DEDUP_MARKER_DATE,
    _TASK_STATE_MARKER_DATE,
    BoardSummaryDto,
    CompanyMemberComparisonDto,
    CompanySummaryDto,
    ProjectSummaryDto,
    SummaryCalculator,
    SystemSummaryDto,
    UserSummaryDto,
    _summary_dedup_key_and_bucket,
    build_summary_cache_key,
)
from app.calculators.task_load import (
    _DEDUP_MARKER_DATE,
    TaskLoadCalculator,
    _dedup_key_and_bucket,
)
from app.config import settings
from app.infrastructure.db import (
    ActionLogModel,
    AnalyticsSummaryModel,
    KtuRecordModel,
    TaskDwellTimeModel,
    UserTaskLoadModel,
)
from app.infrastructure.php_client import PHPClientError
from app.infrastructure.redis_client import RedisClient, RedisUnavailableError, StreamEvent
from app.infrastructure.repositories import (
    ActionLogRepository,
    AnalyticsSummaryRepository,
    KtuRepository,
    TaskDwellTimeRepository,
    UserTaskLoadRepository,
)
from app.orchestration.event_processor import build_default_event_processor
from app.worker import AnalyticsWorker


def _make_empty_php_client() -> Any:
    import httpx

    from app.infrastructure.php_client import PHPClient

    async def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"items": []})

    return PHPClient(base_url="http://webserver", transport=httpx.MockTransport(_handler))


MYSQL_DSN = os.getenv("MYSQL_DSN", settings.mysql_dsn)
REDIS_URL = os.getenv("REDIS_URL", settings.redis_url)


def _make_summary_row(
    *,
    scope_type: str,
    scope_id: int,
    metric_key: str,
    metric_value: Decimal,
    period_start: dt.date | None = None,
    period_end: dt.date | None = None,
) -> AnalyticsSummaryModel:
    return AnalyticsSummaryModel(
        scope_type=scope_type,
        scope_id=scope_id,
        metric_key=metric_key,
        metric_value=metric_value,
        period_start=period_start,
        period_end=period_end,
        calculated_at=dt.datetime(2031, 10, 1, 10, 0, 0),
    )


def test_unit_summary_cache_key_and_dto_roundtrip() -> None:
    assert build_summary_cache_key("system", 0) == "analytics:summary:system:0:all:all"
    assert (
        build_summary_cache_key(
            "project",
            42,
            dt.date(2031, 10, 1),
            dt.date(2031, 10, 31),
        )
        == "analytics:summary:project:42:2031-10-01:2031-10-31"
    )

    user_dto = UserSummaryDto(
        user_id=7,
        total_actions=10,
        actions_by_type={"task_created": 4, "task_completed": 6},
        total_tasks=4,
        active_tasks=1,
        completed_tasks=3,
        avg_total_tasks=3.5,
        avg_active_tasks=1.25,
        avg_completed_tasks=2.25,
        active_projects_count=2,
        accessible_boards_count=5,
        companies_count=1,
        role_distribution={"admin": 1},
        avg_ktu=62.5,
        ktu_projects_count=2,
        ktu_by_project={10: 50.0, 20: 75.0},
        period_start=dt.date(2031, 10, 1),
        period_end=dt.date(2031, 10, 31),
    )
    assert UserSummaryDto.from_dict(user_dto.to_dict()) == user_dto

    project_dto = ProjectSummaryDto(
        project_id=10,
        total_tasks=8,
        active_tasks=2,
        completed_tasks=6,
        conversion_rate=75.0,
        avg_task_lifetime_seconds=3600.5,
        total_actions=20,
        actions_by_type={"task_created": 8},
    )
    assert ProjectSummaryDto.from_dict(project_dto.to_dict()) == project_dto

    board_dto = BoardSummaryDto(
        board_id=3,
        total_tasks=4,
        active_tasks=1,
        completed_tasks=3,
        conversion_rate=75.0,
        avg_task_lifetime_seconds=1200.0,
        total_actions=9,
        actions_by_type={"task_moved": 5},
    )
    assert BoardSummaryDto.from_dict(board_dto.to_dict()) == board_dto

    company_dto = CompanySummaryDto(
        company_id=5,
        total_tasks=12,
        active_tasks=4,
        completed_tasks=8,
        total_actions=30,
        actions_by_type={"task_created": 12},
        active_members_count=2,
        members_comparison=[
            CompanyMemberComparisonDto(
                user_id=7,
                total_actions=18,
                actions_by_type={"task_created": 10},
                avg_total_tasks=5.0,
                avg_active_tasks=2.0,
                avg_completed_tasks=3.0,
            ),
        ],
    )
    assert CompanySummaryDto.from_dict(company_dto.to_dict()) == company_dto

    system_dto = SystemSummaryDto(
        total_actions=100,
        actions_by_type={"task_created": 40},
        total_tasks=40,
        active_tasks=10,
        completed_tasks=30,
        conversion_rate=75.0,
        active_users=5,
        active_projects=3,
        active_companies=2,
        avg_dwell_seconds=900.0,
        avg_task_lifetime_seconds=2700.0,
    )
    assert SystemSummaryDto.from_dict(system_dto.to_dict()) == system_dto


@pytest.mark.asyncio
async def test_unit_summary_handle_event_validation_and_transitions() -> None:
    summary_repo = AsyncMock()
    summary_repo.get_summary.return_value = []
    calc = SummaryCalculator(summary_repo, final_column_ids={99})

    affected = await calc.handle_event(
        {
            "event_type": "TaskCreated",
            "user_id": 10,
            "assignedTo": 10,
            "project_id": 20,
            "board_id": 30,
            "company_id": 40,
            "occurred_at": "2031-10-01T10:00:00Z",
        },
        refresh_cache=False,
    )
    assert {(s, sid) for s, sid, _ in affected} == {
        ("system", 0),
        ("company", 40),
        ("project", 20),
        ("board", 30),
        ("user", 10),
    }

    with pytest.raises(ValueError, match="Missing required field: event_type"):
        await calc.handle_event({})

    with pytest.raises(ValueError, match="period_start cannot be greater than period_end"):
        await calc.calculate_project_summary(
            20,
            period_start=dt.date(2031, 10, 20),
            period_end=dt.date(2031, 10, 10),
        )

    with pytest.raises(ValueError, match="Unsupported scope_type"):
        await calc.get_summary("unknown", 1)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_unit_summary_reads_from_redis_cache_before_db() -> None:
    summary_repo = AsyncMock()
    redis_client = AsyncMock()
    cached_dto = ProjectSummaryDto(
        project_id=77,
        total_tasks=10,
        active_tasks=3,
        completed_tasks=7,
        conversion_rate=70.0,
        avg_task_lifetime_seconds=1800.0,
        total_actions=25,
        actions_by_type={"task_created": 10, "task_completed": 7},
    )
    redis_client.get_cache.return_value = cached_dto.to_dict()

    calc = SummaryCalculator(summary_repo, redis_client=redis_client)
    result = await calc.calculate_project_summary(77)

    assert result == cached_dto
    redis_client.get_cache.assert_awaited_once_with(build_summary_cache_key("project", 77))
    summary_repo.get_summary.assert_not_awaited()


@pytest.mark.asyncio
async def test_unit_summary_falls_back_to_db_when_redis_unavailable() -> None:
    summary_repo = AsyncMock()
    summary_repo.get_summary.return_value = [
        _make_summary_row(
            scope_type="board",
            scope_id=15,
            metric_key="total_tasks",
            metric_value=Decimal("4"),
        ),
        _make_summary_row(
            scope_type="board",
            scope_id=15,
            metric_key="active_tasks",
            metric_value=Decimal("1"),
        ),
        _make_summary_row(
            scope_type="board",
            scope_id=15,
            metric_key="completed_tasks",
            metric_value=Decimal("3"),
        ),
        _make_summary_row(
            scope_type="board",
            scope_id=15,
            metric_key="total_actions",
            metric_value=Decimal("7"),
        ),
        _make_summary_row(
            scope_type="board",
            scope_id=15,
            metric_key="actions.task_created",
            metric_value=Decimal("4"),
        ),
    ]
    redis_client = AsyncMock()
    redis_client.get_cache.side_effect = RedisUnavailableError("down")
    redis_client.set_cache.side_effect = RedisUnavailableError("down")

    calc = SummaryCalculator(summary_repo, redis_client=redis_client)
    result = await calc.calculate_board_summary(15)

    assert result.board_id == 15
    assert result.total_tasks == 4
    assert result.active_tasks == 1
    assert result.completed_tasks == 3
    assert result.conversion_rate == 75.0
    assert result.total_actions == 7
    assert result.actions_by_type == {"task_created": 4}


@pytest.mark.asyncio
async def test_integration_summary_all_five_scopes_persist_and_redis_cache() -> None:
    user_1 = 983_001
    user_2 = 983_002
    project_id = 983_101
    board_id = 983_201
    company_id = 983_301
    task_1 = 983_401
    task_2 = 983_402
    event_day = dt.date(2031, 10, 10)
    event_ids = ["evt-sum-1", "evt-sum-2", "evt-sum-3"]

    engine = create_async_engine(MYSQL_DSN, pool_pre_ping=True)
    session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    redis_client = RedisClient(redis_url=REDIS_URL, default_cache_ttl=120)
    await redis_client.connect()

    try:
        async with session_factory() as session:
            action_repo = ActionLogRepository(session)
            dwell_repo = TaskDwellTimeRepository(session)
            load_repo = UserTaskLoadRepository(session)
            ktu_repo = KtuRepository(session)
            summary_repo = AnalyticsSummaryRepository(session)

            await action_repo.record_action(
                user_id=user_1,
                action_type="TaskCreated",
                entity_type="task",
                entity_id=task_1,
                project_id=project_id,
                board_id=board_id,
                company_id=company_id,
                created_at=dt.datetime(2031, 10, 10, 9, 0, 0),
            )
            await action_repo.record_action(
                user_id=user_1,
                action_type="TaskMovedToColumn",
                entity_type="task",
                entity_id=task_1,
                project_id=project_id,
                board_id=board_id,
                company_id=company_id,
                created_at=dt.datetime(2031, 10, 10, 11, 0, 0),
            )
            await action_repo.record_action(
                user_id=user_2,
                action_type="TaskCreated",
                entity_type="task",
                entity_id=task_2,
                project_id=project_id,
                board_id=board_id,
                company_id=company_id,
                created_at=dt.datetime(2031, 10, 10, 10, 0, 0),
            )

            await dwell_repo.open_interval(
                task_id=task_1,
                column_id=10,
                project_id=project_id,
                board_id=board_id,
                entered_at=dt.datetime(2031, 10, 10, 9, 0, 0),
                user_id=user_1,
            )
            await dwell_repo.close_interval(
                task_id=task_1,
                column_id=10,
                left_at=dt.datetime(2031, 10, 10, 10, 0, 0),
            )
            await dwell_repo.open_interval(
                task_id=task_1,
                column_id=20,
                project_id=project_id,
                board_id=board_id,
                entered_at=dt.datetime(2031, 10, 10, 10, 0, 0),
                user_id=user_1,
            )
            await dwell_repo.close_interval(
                task_id=task_1,
                column_id=20,
                left_at=dt.datetime(2031, 10, 10, 11, 0, 0),
            )

            await load_repo.upsert_daily_load(
                user_id=user_1,
                project_id=None,
                date=event_day,
                total_tasks=1,
                active_tasks=0,
                completed_tasks=1,
            )
            await load_repo.upsert_daily_load(
                user_id=user_2,
                project_id=None,
                date=event_day,
                total_tasks=1,
                active_tasks=1,
                completed_tasks=0,
            )

            await ktu_repo.upsert_ktu(
                user_id=user_1,
                project_id=project_id,
                period_start=dt.date(2031, 10, 1),
                period_end=dt.date(2031, 10, 31),
                user_sp_sum=Decimal("8.00"),
                total_sp_sum=Decimal("10.00"),
                ktu_value=Decimal("80.00"),
                calculated_at=dt.datetime(2031, 10, 10, 12, 0, 0),
            )

            task_load_calc = TaskLoadCalculator(
                repository=load_repo,
                summary_repository=summary_repo,
            )
            await task_load_calc.handle_project_member_added(
                user_id=user_1,
                project_id=project_id,
                boards_count=2,
                occurred_at=dt.datetime(2031, 10, 10, 8, 0, 0),
            )
            await task_load_calc.handle_company_member_added(
                user_id=user_1,
                company_id=company_id,
                role="Admin",
                occurred_at=dt.datetime(2031, 10, 10, 8, 0, 0),
            )
            await session.commit()

            summary_calc = SummaryCalculator(
                summary_repository=summary_repo,
                action_log_repository=action_repo,
                dwell_time_repository=dwell_repo,
                task_load_repository=load_repo,
                ktu_repository=ktu_repo,
                redis_client=redis_client,
            )

            events = [
                {
                    "event_id": event_ids[0],
                    "event_type": "TaskCreated",
                    "user_id": user_1,
                    "assignedTo": user_1,
                    "project_id": project_id,
                    "board_id": board_id,
                    "company_id": company_id,
                    "occurred_at": "2031-10-10T09:00:00Z",
                },
                {
                    "event_id": event_ids[1],
                    "event_type": "TaskCreated",
                    "user_id": user_2,
                    "assignedTo": user_2,
                    "project_id": project_id,
                    "board_id": board_id,
                    "company_id": company_id,
                    "occurred_at": "2031-10-10T10:00:00Z",
                },
                {
                    "event_id": event_ids[2],
                    "event_type": "TaskMovedToColumn",
                    "user_id": user_1,
                    "assignedTo": user_1,
                    "was_final": False,
                    "is_final": True,
                    "project_id": project_id,
                    "board_id": board_id,
                    "company_id": company_id,
                    "occurred_at": "2031-10-10T11:00:00Z",
                },
            ]
            for ev in events:
                await summary_calc.handle_event(ev, refresh_cache=False)
            await session.commit()

            user_summary = await summary_calc.calculate_user_summary(
                user_1,
                period_start=event_day,
                period_end=event_day,
                use_cache=False,
                persist=False,
            )
            assert user_summary.total_actions == 2
            assert user_summary.actions_by_type == {"TaskCreated": 1, "TaskMovedToColumn": 1}
            assert (
                user_summary.total_tasks,
                user_summary.active_tasks,
                user_summary.completed_tasks,
            ) == (1, 0, 1)
            assert user_summary.active_projects_count == 1
            assert user_summary.accessible_boards_count == 2
            assert user_summary.companies_count == 1
            assert user_summary.role_distribution == {"admin": 1}
            assert user_summary.avg_ktu == 80.0
            assert user_summary.ktu_projects_count == 1
            assert user_summary.ktu_by_project == {project_id: 80.0}

            project_summary = await summary_calc.calculate_project_summary(
                project_id,
                period_start=event_day,
                period_end=event_day,
                use_cache=False,
            )
            assert (
                project_summary.total_tasks,
                project_summary.active_tasks,
                project_summary.completed_tasks,
            ) == (2, 1, 1)
            assert project_summary.conversion_rate == 50.0
            assert project_summary.avg_task_lifetime_seconds == 7200.0
            assert project_summary.total_actions == 3

            board_summary = await summary_calc.calculate_board_summary(
                board_id,
                period_start=event_day,
                period_end=event_day,
                use_cache=False,
            )
            assert board_summary.conversion_rate == 50.0
            assert board_summary.avg_task_lifetime_seconds == 7200.0
            assert board_summary.total_actions == 3

            company_summary = await summary_calc.calculate_company_summary(
                company_id,
                period_start=event_day,
                period_end=event_day,
                use_cache=False,
            )
            assert company_summary.total_actions == 3
            assert company_summary.active_members_count == 2
            assert [m.user_id for m in company_summary.members_comparison] == [user_1, user_2]
            assert company_summary.members_comparison[0].total_actions == 2
            assert company_summary.members_comparison[1].total_actions == 1

            system_summary = await summary_calc.calculate_system_summary(
                period_start=event_day,
                period_end=event_day,
                use_cache=False,
            )
            assert system_summary.total_actions >= 3
            assert system_summary.active_users >= 2
            assert system_summary.active_projects >= 1
            assert system_summary.active_companies >= 1
            assert system_summary.avg_dwell_seconds == 3600.0
            assert system_summary.avg_task_lifetime_seconds == 7200.0

            cached_project = await redis_client.get_cache(
                build_summary_cache_key("project", project_id, event_day, event_day)
            )
            assert cached_project is not None
            assert cached_project["conversion_rate"] == 50.0
            assert cached_project["avg_task_lifetime_seconds"] == 7200.0

            cached_company = await redis_client.get_cache(
                build_summary_cache_key("company", company_id, event_day, event_day)
            )
            assert cached_company is not None
            assert len(cached_company["members_comparison"]) == 2
    finally:
        for scope_type, scope_id in (
            ("user", user_1),
            ("user", user_2),
            ("project", project_id),
            ("board", board_id),
            ("company", company_id),
            ("system", 0),
        ):
            await redis_client.invalidate_by_pattern(f"analytics:summary:{scope_type}:{scope_id}:*")
        await redis_client.close()

        summary_dedup_keys = [_summary_dedup_key_and_bucket(eid)[0] for eid in event_ids]
        async with session_factory() as cleanup:
            await cleanup.execute(
                delete(ActionLogModel).where(ActionLogModel.project_id == project_id)
            )
            await cleanup.execute(
                delete(TaskDwellTimeModel).where(TaskDwellTimeModel.project_id == project_id)
            )
            await cleanup.execute(
                delete(UserTaskLoadModel).where(UserTaskLoadModel.user_id.in_([user_1, user_2]))
            )
            await cleanup.execute(
                delete(KtuRecordModel).where(KtuRecordModel.project_id == project_id)
            )
            await cleanup.execute(
                delete(AnalyticsSummaryModel).where(
                    (
                        (AnalyticsSummaryModel.period_start == event_day)
                        & (AnalyticsSummaryModel.period_end == event_day)
                    )
                    | (
                        (AnalyticsSummaryModel.scope_type == "user")
                        & (AnalyticsSummaryModel.scope_id.in_([user_1, user_2]))
                    )
                    | (
                        (AnalyticsSummaryModel.period_start == _SUMMARY_DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.period_end == _SUMMARY_DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.metric_key.in_(summary_dedup_keys))
                    )
                )
            )
            await cleanup.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_integration_summary_worker_async_updates_mysql_and_redis() -> None:
    stream = f"analytics:test:summary:{uuid.uuid4().hex[:8]}"
    group = f"grp-{uuid.uuid4().hex[:6]}"
    user_id = 983_501
    project_id = 983_601
    board_id = 983_701
    company_id = 983_801
    task_id = 983_901
    event_day = dt.date(2031, 10, 12)
    event_ids = ["evt-wrk-sum-1", "evt-wrk-sum-2"]

    engine = create_async_engine(MYSQL_DSN, pool_pre_ping=True)
    session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    seed_redis = RedisClient(redis_url=REDIS_URL, stream_name=stream, consumer_group=group)
    worker_redis = RedisClient(redis_url=REDIS_URL, stream_name=stream, consumer_group=group)
    await seed_redis.connect()
    await seed_redis.ensure_consumer_group(stream)

    worker_task: asyncio.Task[None] | None = None
    worker: AnalyticsWorker | None = None

    try:
        import httpx

        from app.infrastructure.php_client import PHPClient

        async def _worker_php(request: httpx.Request) -> httpx.Response:
            if request.url.path == f"/board/{board_id}/column":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {"id": 10, "name": "To Do", "isFinal": False},
                            {"id": 99, "name": "Done", "isFinal": True},
                        ]
                    },
                )
            if request.url.path == f"/project/{project_id}/board":
                return httpx.Response(
                    200,
                    json={"items": [{"id": board_id, "projectId": project_id}]},
                )
            if request.url.path == f"/project/{project_id}/member":
                return httpx.Response(
                    200,
                    json={"items": [{"userId": user_id, "role": "developer"}]},
                )
            if request.url.path == "/task-priority":
                return httpx.Response(200, json={"items": []})
            if request.url.path == "/task":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": task_id,
                                "boardId": board_id,
                                "columnId": 99,
                                "assignedTo": user_id,
                                "createdAt": "2031-10-12T09:00:00Z",
                                "updatedAt": "2031-10-12T10:00:00Z",
                            }
                        ]
                    },
                )
            if request.url.path == f"/task/{task_id}/sticker":
                return httpx.Response(
                    200,
                    json={"items": [{"id": 1, "name": "SP", "data": {"value": 3}}]},
                )
            return httpx.Response(404, json={"error": "Not found"})

        worker_php = PHPClient(
            base_url="http://webserver",
            transport=httpx.MockTransport(_worker_php),
        )
        await worker_php.connect()

        await seed_redis.publish_event(
            {
                "event_id": event_ids[0],
                "event_type": "TaskCreated",
                "entity_type": "Task",
                "entity_id": task_id,
                "task_id": task_id,
                "user_id": user_id,
                "assignedTo": user_id,
                "project_id": project_id,
                "board_id": board_id,
                "company_id": company_id,
                "payload": {"column_id": 10, "assignedTo": user_id},
                "occurred_at": "2031-10-12T09:00:00Z",
            },
            stream=stream,
        )
        await seed_redis.publish_event(
            {
                "event_id": event_ids[1],
                "event_type": "TaskMovedToColumn",
                "entity_type": "Task",
                "entity_id": task_id,
                "task_id": task_id,
                "user_id": user_id,
                "assignedTo": user_id,
                "project_id": project_id,
                "board_id": board_id,
                "company_id": company_id,
                "payload": {"oldColumnId": 10, "newColumnId": 99},
                "occurred_at": "2031-10-12T10:00:00Z",
            },
            stream=stream,
        )

        processor = build_default_event_processor(
            engine,
            php_client=worker_php,
            redis_client=worker_redis,
        )
        worker = AnalyticsWorker(
            redis_client=worker_redis,
            event_processor=processor,
            consumer_name="summary-e2e-worker",
            batch_size=10,
            block_ms=50,
            reclaim_idle_ms=60_000,
            base_backoff=0.05,
            max_backoff=0.1,
        )
        worker_task = asyncio.create_task(worker.run())

        deadline = asyncio.get_running_loop().time() + 10.0
        while asyncio.get_running_loop().time() < deadline:
            groups = await seed_redis._get_client().xinfo_groups(stream)
            group_info = next((g for g in groups if g["name"] == group), None)
            entries_read = group_info.get("entries-read") if group_info is not None else None
            if (
                group_info is not None
                and isinstance(entries_read, int)
                and entries_read >= 2
                and group_info["pending"] == 0
            ):
                break
            await asyncio.sleep(0.05)

        worker.request_shutdown()
        await asyncio.wait_for(worker_task, timeout=5.0)
        worker_task = None

        cached_project = await seed_redis.get_cache(
            build_summary_cache_key("project", project_id, event_day, event_day)
        )
        assert cached_project is not None
        assert cached_project["total_tasks"] == 1
        assert cached_project["active_tasks"] == 0
        assert cached_project["completed_tasks"] == 1
        assert cached_project["conversion_rate"] == 100.0

        cached_board = await seed_redis.get_cache(
            build_summary_cache_key("board", board_id, event_day, event_day)
        )
        assert cached_board is not None
        assert cached_board["conversion_rate"] == 100.0

        cached_user = await seed_redis.get_cache(
            build_summary_cache_key("user", user_id, event_day, event_day)
        )
        assert cached_user is not None
        assert cached_user["total_actions"] == 2
        assert cached_user["avg_ktu"] == 100.0

        cached_company = await seed_redis.get_cache(
            build_summary_cache_key("company", company_id, event_day, event_day)
        )
        assert cached_company is not None
        assert cached_company["total_actions"] == 2

        cached_system = await seed_redis.get_cache(
            build_summary_cache_key("system", 0, event_day, event_day)
        )
        assert cached_system is not None
        assert cached_system["total_actions"] >= 2

        async with session_factory() as session:
            rows = await AnalyticsSummaryRepository(session).get_summary(
                scope_type="project",
                scope_id=project_id,
                period_start=event_day,
                period_end=event_day,
            )
            by_key = {row.metric_key: row.metric_value for row in rows}
            assert by_key["total_tasks"] == Decimal("1.0000")
            assert by_key["completed_tasks"] == Decimal("1.0000")
            assert by_key["conversion_rate"] == Decimal("100.0000")
    finally:
        if worker_task is not None and not worker_task.done():
            if worker is not None:
                worker.request_shutdown()
            await asyncio.wait_for(worker_task, timeout=5.0)
        for scope_type, scope_id in (
            ("user", user_id),
            ("project", project_id),
            ("board", board_id),
            ("company", company_id),
            ("system", 0),
        ):
            await seed_redis.invalidate_by_pattern(f"analytics:summary:{scope_type}:{scope_id}:*")
        await seed_redis._get_client().delete(stream)
        await seed_redis.close()

        task_load_keys = [_dedup_key_and_bucket(eid)[0] for eid in event_ids]
        summary_keys = [_summary_dedup_key_and_bucket(eid)[0] for eid in event_ids]
        async with session_factory() as cleanup:
            await cleanup.execute(
                delete(UserTaskLoadModel).where(UserTaskLoadModel.user_id == user_id)
            )
            await cleanup.execute(
                delete(KtuRecordModel).where(KtuRecordModel.project_id == project_id)
            )
            await cleanup.execute(
                delete(AnalyticsSummaryModel).where(
                    (
                        (AnalyticsSummaryModel.period_start == event_day)
                        & (AnalyticsSummaryModel.period_end == event_day)
                    )
                    | (
                        (AnalyticsSummaryModel.period_start == _DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.period_end == _DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.metric_key.in_(task_load_keys))
                    )
                    | (
                        (AnalyticsSummaryModel.period_start == _SUMMARY_DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.period_end == _SUMMARY_DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.metric_key.in_(summary_keys))
                    )
                )
            )
            await cleanup.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_integration_summary_interruption_before_marker_and_message_id_dedup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_1 = 984_001
    user_2 = 984_002
    project_1 = 984_101
    project_2 = 984_102
    event_day = dt.date(2031, 10, 15)
    interrupted_event_id = "evt-sum-interrupted-1"
    stream_message_id = "1700000000123-0"

    engine = create_async_engine(MYSQL_DSN, pool_pre_ping=True)
    session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    redis_client = RedisClient(redis_url=REDIS_URL, default_cache_ttl=120)
    await redis_client.connect()

    try:
        original_mark = SummaryCalculator._mark_event_processed
        failed_once = {"triggered": False}

        async def _fail_before_summary_marker(
            self: SummaryCalculator,
            event_id: str,
            occurred_at: dt.datetime,
        ) -> None:
            if event_id == interrupted_event_id and not failed_once["triggered"]:
                failed_once["triggered"] = True
                raise RuntimeError("Simulated crash before summary dedup marker")
            await original_mark(self, event_id, occurred_at)

        monkeypatch.setattr(
            SummaryCalculator,
            "_mark_event_processed",
            _fail_before_summary_marker,
        )

        processor = build_default_event_processor(
            engine, php_client=_make_empty_php_client(), redis_client=redis_client
        )
        interrupted_payload = {
            "event_id": interrupted_event_id,
            "event_type": "TaskCreated",
            "entity_type": "Task",
            "task_id": 984_501,
            "board_id": 1,
            "payload": {"column_id": 10},
            "user_id": user_1,
            "assignee_id": user_1,
            "project_id": project_1,
            "occurred_at": "2031-10-15T09:00:00Z",
        }

        with pytest.raises(RuntimeError, match="Simulated crash before summary dedup marker"):
            await processor.process_event(interrupted_payload)

        async with session_factory() as session:
            stmt = select(AnalyticsSummaryModel).where(
                AnalyticsSummaryModel.scope_type == "project",
                AnalyticsSummaryModel.scope_id == project_1,
                AnalyticsSummaryModel.period_start == event_day,
                AnalyticsSummaryModel.period_end == event_day,
            )
            assert list((await session.scalars(stmt)).all()) == []

        assert (
            await redis_client.get_cache(
                build_summary_cache_key("project", project_1, event_day, event_day)
            )
            is None
        )

        await processor.process_event(interrupted_payload)
        await processor.process_event(interrupted_payload)

        async with session_factory() as session:
            rows = await AnalyticsSummaryRepository(session).get_summary(
                scope_type="project",
                scope_id=project_1,
                period_start=event_day,
                period_end=event_day,
            )
            metrics = {row.metric_key: row.metric_value for row in rows}
            assert metrics["total_tasks"] == Decimal("1.0000")
            assert metrics["active_tasks"] == Decimal("1.0000")
            assert metrics["total_actions"] == Decimal("1.0000")

        payload_without_event_id = {
            "event_type": "TaskCreated",
            "entity_type": "Task",
            "task_id": 984_502,
            "board_id": 1,
            "payload": {"column_id": 10},
            "user_id": user_2,
            "assignee_id": user_2,
            "project_id": project_2,
            "occurred_at": "2031-10-15T10:00:00Z",
        }

        class _StubRedis:
            async def ack_event(self, message_id: str) -> None:
                return None

        worker = AnalyticsWorker(
            redis_client=_StubRedis(),  # type: ignore[arg-type]
            event_processor=processor,
        )
        stream_event = StreamEvent(
            message_id=stream_message_id,
            payload=payload_without_event_id,
        )
        await worker._process_and_ack(stream_event)
        await worker._process_and_ack(stream_event)

        async with session_factory() as session:
            rows = await AnalyticsSummaryRepository(session).get_summary(
                scope_type="project",
                scope_id=project_2,
                period_start=event_day,
                period_end=event_day,
            )
            metrics = {row.metric_key: row.metric_value for row in rows}
            assert metrics["total_tasks"] == Decimal("1.0000")
            assert metrics["active_tasks"] == Decimal("1.0000")
            assert metrics["total_actions"] == Decimal("1.0000")
    finally:
        for scope_type, scope_id in (
            ("user", user_1),
            ("user", user_2),
            ("project", project_1),
            ("project", project_2),
            ("system", 0),
        ):
            await redis_client.invalidate_by_pattern(f"analytics:summary:{scope_type}:{scope_id}:*")
        await redis_client.close()

        task_load_keys = [
            _dedup_key_and_bucket(interrupted_event_id)[0],
            _dedup_key_and_bucket(stream_message_id)[0],
        ]
        summary_keys = [
            _summary_dedup_key_and_bucket(interrupted_event_id)[0],
            _summary_dedup_key_and_bucket(stream_message_id)[0],
        ]
        async with session_factory() as cleanup:
            await cleanup.execute(
                delete(UserTaskLoadModel).where(UserTaskLoadModel.user_id.in_([user_1, user_2]))
            )
            await cleanup.execute(
                delete(AnalyticsSummaryModel).where(
                    (
                        (AnalyticsSummaryModel.period_start == event_day)
                        & (AnalyticsSummaryModel.period_end == event_day)
                    )
                    | (
                        (AnalyticsSummaryModel.period_start == _DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.period_end == _DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.metric_key.in_(task_load_keys))
                    )
                    | (
                        (AnalyticsSummaryModel.period_start == _SUMMARY_DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.period_end == _SUMMARY_DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.metric_key.in_(summary_keys))
                    )
                )
            )
            await cleanup.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_integration_summary_cross_day_transitions_and_redis_cache() -> None:
    user_1 = 985_001
    project_1 = 985_101
    board_1 = 985_201
    company_1 = 985_301
    project_2 = 985_102
    board_2 = 985_202
    company_2 = 985_302
    day_1 = dt.date(2031, 11, 1)
    day_2 = dt.date(2031, 11, 2)
    day_3 = dt.date(2031, 11, 3)
    event_ids = [
        "evt-crossday-1-create",
        "evt-crossday-1-delete",
        "evt-crossday-2-create",
        "evt-crossday-2-complete",
        "evt-crossday-2-reopen",
    ]

    engine = create_async_engine(MYSQL_DSN, pool_pre_ping=True)
    session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    redis_client = RedisClient(redis_url=REDIS_URL, default_cache_ttl=120)
    await redis_client.connect()

    try:
        processor = build_default_event_processor(
            engine, php_client=_make_empty_php_client(), redis_client=redis_client
        )

        await processor.process_event(
            {
                "event_id": event_ids[0],
                "event_type": "TaskCreated",
                "entity_type": "Task",
                "task_id": 985_501,
                "payload": {"column_id": 10},
                "user_id": user_1,
                "assignee_id": user_1,
                "project_id": project_1,
                "board_id": board_1,
                "company_id": company_1,
                "occurred_at": "2031-11-01T10:00:00Z",
            }
        )
        await processor.process_event(
            {
                "event_id": event_ids[1],
                "event_type": "TaskSoftDeleted",
                "task_id": 985_501,
                "user_id": user_1,
                "assignee_id": user_1,
                "project_id": project_1,
                "board_id": board_1,
                "company_id": company_1,
                "occurred_at": "2031-11-02T10:00:00Z",
            }
        )

        async with session_factory() as session:
            calc = SummaryCalculator(
                summary_repository=AnalyticsSummaryRepository(session),
                redis_client=redis_client,
            )
            proj_1_summary = await calc.calculate_project_summary(project_1, use_cache=True)
            board_1_summary = await calc.calculate_board_summary(board_1, use_cache=True)
            comp_1_summary = await calc.calculate_company_summary(company_1, use_cache=True)

            assert (proj_1_summary.total_tasks, proj_1_summary.active_tasks) == (0, 0)
            assert (board_1_summary.total_tasks, board_1_summary.active_tasks) == (0, 0)
            assert (comp_1_summary.total_tasks, comp_1_summary.active_tasks) == (0, 0)

        cached_proj_1 = await redis_client.get_cache(build_summary_cache_key("project", project_1))
        assert cached_proj_1 is not None
        assert (cached_proj_1["total_tasks"], cached_proj_1["active_tasks"]) == (0, 0)

        await processor.process_event(
            {
                "event_id": event_ids[2],
                "event_type": "TaskCreated",
                "entity_type": "Task",
                "task_id": 985_502,
                "payload": {"column_id": 10},
                "user_id": user_1,
                "assignee_id": user_1,
                "project_id": project_2,
                "board_id": board_2,
                "company_id": company_2,
                "occurred_at": "2031-11-01T11:00:00Z",
            }
        )
        await processor.process_event(
            {
                "event_id": event_ids[3],
                "event_type": "TaskMovedToColumn",
                "entity_type": "Task",
                "payload": {"oldColumnId": 10, "newColumnId": 99},
                "was_final": False,
                "is_final": True,
                "task_id": 985_502,
                "user_id": user_1,
                "assignee_id": user_1,
                "project_id": project_2,
                "board_id": board_2,
                "company_id": company_2,
                "occurred_at": "2031-11-02T11:00:00Z",
            }
        )
        await processor.process_event(
            {
                "event_id": event_ids[4],
                "event_type": "TaskMovedToColumn",
                "entity_type": "Task",
                "payload": {"oldColumnId": 99, "newColumnId": 10},
                "was_final": True,
                "is_final": False,
                "task_id": 985_502,
                "user_id": user_1,
                "assignee_id": user_1,
                "project_id": project_2,
                "board_id": board_2,
                "company_id": company_2,
                "occurred_at": "2031-11-03T11:00:00Z",
            }
        )

        async with session_factory() as session:
            calc = SummaryCalculator(
                summary_repository=AnalyticsSummaryRepository(session),
                redis_client=redis_client,
            )
            proj_2_summary = await calc.calculate_project_summary(project_2, use_cache=True)
            board_2_summary = await calc.calculate_board_summary(board_2, use_cache=True)

            assert (
                proj_2_summary.total_tasks,
                proj_2_summary.active_tasks,
                proj_2_summary.completed_tasks,
                proj_2_summary.conversion_rate,
            ) == (1, 1, 0, 0.0)
            assert (
                board_2_summary.total_tasks,
                board_2_summary.active_tasks,
                board_2_summary.completed_tasks,
                board_2_summary.conversion_rate,
            ) == (1, 1, 0, 0.0)

        cached_proj_2 = await redis_client.get_cache(build_summary_cache_key("project", project_2))
        assert cached_proj_2 is not None
        assert (
            cached_proj_2["active_tasks"],
            cached_proj_2["completed_tasks"],
            cached_proj_2["conversion_rate"],
        ) == (1, 0, 0.0)
    finally:
        for scope_type, scope_id in (
            ("user", user_1),
            ("project", project_1),
            ("board", board_1),
            ("company", company_1),
            ("project", project_2),
            ("board", board_2),
            ("company", company_2),
            ("system", 0),
        ):
            await redis_client.invalidate_by_pattern(f"analytics:summary:{scope_type}:{scope_id}:*")
        await redis_client.close()

        task_load_keys = [_dedup_key_and_bucket(eid)[0] for eid in event_ids]
        summary_keys = [_summary_dedup_key_and_bucket(eid)[0] for eid in event_ids]
        async with session_factory() as cleanup:
            await cleanup.execute(
                delete(TaskDwellTimeModel).where(
                    TaskDwellTimeModel.project_id.in_([project_1, project_2])
                )
            )
            await cleanup.execute(
                delete(UserTaskLoadModel).where(UserTaskLoadModel.user_id == user_1)
            )
            await cleanup.execute(
                delete(KtuRecordModel).where(KtuRecordModel.project_id.in_([project_1, project_2]))
            )
            await cleanup.execute(
                delete(AnalyticsSummaryModel).where(
                    AnalyticsSummaryModel.period_start.in_([day_1, day_2, day_3])
                    | (
                        (AnalyticsSummaryModel.period_start == _DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.period_end == _DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.metric_key.in_(task_load_keys))
                    )
                    | (
                        (AnalyticsSummaryModel.period_start == _SUMMARY_DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.period_end == _SUMMARY_DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.metric_key.in_(summary_keys))
                    )
                )
            )
            await cleanup.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_integration_api_summary_readers_consistent_with_signed_daily_deltas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = 986_001
    project_1 = 986_101
    board_1 = 986_201
    company_1 = 986_301
    project_2 = 986_102
    board_2 = 986_202
    company_2 = 986_302
    day_1 = dt.date(2031, 12, 8)
    day_2 = dt.date(2031, 12, 9)
    day_3 = dt.date(2031, 12, 10)
    event_ids = [
        "evt-api-sync-1-create",
        "evt-api-sync-1-delete",
        "evt-api-sync-2-create",
        "evt-api-sync-2-complete",
        "evt-api-sync-2-reopen",
    ]

    monkeypatch.setenv("MYSQL_DSN", MYSQL_DSN)
    monkeypatch.setenv("DATABASE_URL", MYSQL_DSN)

    engine = create_async_engine(MYSQL_DSN, pool_pre_ping=True)
    session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    try:
        processor = build_default_event_processor(engine, php_client=_make_empty_php_client())

        await processor.process_event(
            {
                "event_id": event_ids[0],
                "event_type": "TaskCreated",
                "entity_type": "Task",
                "task_id": 986_501,
                "payload": {"column_id": 10},
                "user_id": user_id,
                "assignee_id": user_id,
                "project_id": project_1,
                "board_id": board_1,
                "company_id": company_1,
                "occurred_at": "2031-12-08T10:00:00Z",
            }
        )
        await processor.process_event(
            {
                "event_id": event_ids[1],
                "event_type": "TaskSoftDeleted",
                "task_id": 986_501,
                "user_id": user_id,
                "assignee_id": user_id,
                "project_id": project_1,
                "board_id": board_1,
                "company_id": company_1,
                "occurred_at": "2031-12-09T10:00:00Z",
            }
        )

        proj_1_day2 = await fetch_project_summary(project_1, day_2, day_2)
        board_1_day2 = await fetch_board_summary(board_1, day_2, day_2)
        proj_1_all = await fetch_project_summary(project_1, None, None)
        board_1_all = await fetch_board_summary(board_1, None, None)

        assert (proj_1_day2.totalTasks, proj_1_day2.activeTasks, proj_1_day2.completedTasks) == (
            0,
            0,
            0,
        )
        assert (
            board_1_day2.totalTasks,
            board_1_day2.activeTasks,
            board_1_day2.completedTasks,
        ) == (0, 0, 0)
        assert (proj_1_all.totalTasks, proj_1_all.activeTasks, proj_1_all.conversionRate) == (
            0,
            0,
            0.0,
        )
        assert (board_1_all.totalTasks, board_1_all.activeTasks, board_1_all.conversionRate) == (
            0,
            0,
            0.0,
        )

        async with session_factory() as session:
            comp_1_day2 = await fetch_company_summary(
                session,
                company_id=company_1,
                company_name="CrossDayCo",
                members=[],
                period_start=day_2,
                period_end=day_2,
            )
            comp_1_all = await fetch_company_summary(
                session,
                company_id=company_1,
                company_name="CrossDayCo",
                members=[],
                period_start=None,
                period_end=None,
            )
            sys_day2 = await fetch_system_summary(
                session,
                period_start=day_2,
                period_end=day_2,
            )
            sys_all = await fetch_system_summary(
                session,
                period_start=None,
                period_end=None,
            )

        assert (comp_1_day2.totalTasks, comp_1_day2.activeTasks, comp_1_day2.completedTasks) == (
            0,
            0,
            0,
        )
        assert (comp_1_all.totalTasks, comp_1_all.activeTasks, comp_1_all.completedTasks) == (
            0,
            0,
            0,
        )
        assert (sys_day2.totalTasks, sys_day2.activeTasks, sys_day2.completedTasks) == (0, 0, 0)
        assert sys_all.totalTasks >= 0
        assert sys_all.activeTasks >= 0
        assert sys_all.completedTasks >= 0

        await processor.process_event(
            {
                "event_id": event_ids[2],
                "event_type": "TaskCreated",
                "entity_type": "Task",
                "task_id": 986_502,
                "payload": {"column_id": 10},
                "user_id": user_id,
                "assignee_id": user_id,
                "project_id": project_2,
                "board_id": board_2,
                "company_id": company_2,
                "occurred_at": "2031-12-08T11:00:00Z",
            }
        )
        await processor.process_event(
            {
                "event_id": event_ids[3],
                "event_type": "TaskMovedToColumn",
                "entity_type": "Task",
                "payload": {"oldColumnId": 10, "newColumnId": 99},
                "was_final": False,
                "is_final": True,
                "task_id": 986_502,
                "user_id": user_id,
                "assignee_id": user_id,
                "project_id": project_2,
                "board_id": board_2,
                "company_id": company_2,
                "occurred_at": "2031-12-09T11:00:00Z",
            }
        )
        await processor.process_event(
            {
                "event_id": event_ids[4],
                "event_type": "TaskMovedToColumn",
                "entity_type": "Task",
                "payload": {"oldColumnId": 99, "newColumnId": 10},
                "was_final": True,
                "is_final": False,
                "task_id": 986_502,
                "user_id": user_id,
                "assignee_id": user_id,
                "project_id": project_2,
                "board_id": board_2,
                "company_id": company_2,
                "occurred_at": "2031-12-10T11:00:00Z",
            }
        )

        proj_2_all = await fetch_project_summary(project_2, None, None)
        board_2_all = await fetch_board_summary(board_2, None, None)
        proj_2_day2 = await fetch_project_summary(project_2, day_2, day_2)
        proj_2_day3 = await fetch_project_summary(project_2, day_3, day_3)

        assert (
            proj_2_all.totalTasks,
            proj_2_all.activeTasks,
            proj_2_all.completedTasks,
            proj_2_all.conversionRate,
        ) == (1, 1, 0, 0.0)
        assert (
            board_2_all.totalTasks,
            board_2_all.activeTasks,
            board_2_all.completedTasks,
            board_2_all.conversionRate,
        ) == (1, 1, 0, 0.0)
        assert (proj_2_day2.totalTasks, proj_2_day2.activeTasks, proj_2_day2.completedTasks) == (
            0,
            0,
            1,
        )
        assert (proj_2_day3.totalTasks, proj_2_day3.activeTasks, proj_2_day3.completedTasks) == (
            0,
            1,
            0,
        )
    finally:
        task_load_keys = [_dedup_key_and_bucket(eid)[0] for eid in event_ids]
        summary_keys = [_summary_dedup_key_and_bucket(eid)[0] for eid in event_ids]
        async with session_factory() as cleanup:
            await cleanup.execute(
                delete(TaskDwellTimeModel).where(
                    TaskDwellTimeModel.project_id.in_([project_1, project_2])
                )
            )
            await cleanup.execute(
                delete(UserTaskLoadModel).where(UserTaskLoadModel.user_id == user_id)
            )
            await cleanup.execute(
                delete(KtuRecordModel).where(KtuRecordModel.project_id.in_([project_1, project_2]))
            )
            await cleanup.execute(
                delete(AnalyticsSummaryModel).where(
                    AnalyticsSummaryModel.period_start.in_([day_1, day_2, day_3])
                    | (
                        (AnalyticsSummaryModel.period_start == _DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.period_end == _DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.metric_key.in_(task_load_keys))
                    )
                    | (
                        (AnalyticsSummaryModel.period_start == _SUMMARY_DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.period_end == _SUMMARY_DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.metric_key.in_(summary_keys))
                    )
                )
            )
            await cleanup.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_integration_summary_persisted_all_time_and_range_idempotency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = 987_001
    project_1 = 987_101
    board_1 = 987_201
    company_1 = 987_301
    project_2 = 987_102
    board_2 = 987_202
    company_2 = 987_302
    day_1 = dt.date(2031, 12, 7)
    day_2 = dt.date(2031, 12, 8)
    event_ids = [
        "evt-persist-sync-1-create",
        "evt-persist-sync-1-delete",
        "evt-persist-range-2-create",
    ]

    monkeypatch.setenv("MYSQL_DSN", MYSQL_DSN)
    monkeypatch.setenv("DATABASE_URL", MYSQL_DSN)

    engine = create_async_engine(MYSQL_DSN, pool_pre_ping=True)
    session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    redis_client = RedisClient(redis_url=REDIS_URL, default_cache_ttl=120)
    await redis_client.connect()

    try:
        processor = build_default_event_processor(
            engine, php_client=_make_empty_php_client(), redis_client=redis_client
        )

        async with session_factory() as session:
            baseline_sys = (
                await fetch_system_summary(session, period_start=None, period_end=None)
            ).totalTasks

        await processor.process_event(
            {
                "event_id": event_ids[0],
                "event_type": "TaskCreated",
                "entity_type": "Task",
                "task_id": 987_501,
                "payload": {"column_id": 10},
                "user_id": user_id,
                "assignee_id": user_id,
                "project_id": project_1,
                "board_id": board_1,
                "company_id": company_1,
                "occurred_at": "2031-12-07T10:00:00Z",
            }
        )

        async with session_factory() as session:
            calc = SummaryCalculator(
                summary_repository=AnalyticsSummaryRepository(session),
                redis_client=redis_client,
            )
            await calc.calculate_project_summary(project_1, use_cache=False, persist=True)
            await calc.calculate_board_summary(board_1, use_cache=False, persist=True)
            await calc.calculate_company_summary(company_1, use_cache=False, persist=True)
            await calc.calculate_system_summary(use_cache=False, persist=True)
            await session.commit()

        await processor.process_event(
            {
                "event_id": event_ids[1],
                "event_type": "TaskSoftDeleted",
                "task_id": 987_501,
                "user_id": user_id,
                "assignee_id": user_id,
                "project_id": project_1,
                "board_id": board_1,
                "company_id": company_1,
                "occurred_at": "2031-12-08T10:00:00Z",
            }
        )

        proj_1_api = await fetch_project_summary(project_1, None, None)
        board_1_api = await fetch_board_summary(board_1, None, None)
        assert (proj_1_api.totalTasks, proj_1_api.activeTasks) == (0, 0)
        assert (board_1_api.totalTasks, board_1_api.activeTasks) == (0, 0)

        async with session_factory() as session:
            calc = SummaryCalculator(
                summary_repository=AnalyticsSummaryRepository(session),
                redis_client=redis_client,
            )
            comp_1_api = await fetch_company_summary(
                session,
                company_id=company_1,
                company_name="PersistCo",
                members=[],
                period_start=None,
                period_end=None,
            )
            sys_api_after_delete = await fetch_system_summary(
                session,
                period_start=None,
                period_end=None,
            )
            assert (comp_1_api.totalTasks, comp_1_api.activeTasks) == (0, 0)
            assert sys_api_after_delete.totalTasks == baseline_sys

            proj_1_calc = await calc.calculate_project_summary(project_1, use_cache=True)
            assert (proj_1_calc.total_tasks, proj_1_calc.active_tasks) == (0, 0)

            all_time_rows = await AnalyticsSummaryRepository(session).get_summary(
                scope_type="project",
                scope_id=project_1,
                period_start=None,
                period_end=None,
            )
            all_time_map = {row.metric_key: row.metric_value for row in all_time_rows}
            assert all_time_map["total_tasks"] == Decimal("0.0000")
            assert all_time_map["active_tasks"] == Decimal("0.0000")

        await processor.process_event(
            {
                "event_id": event_ids[2],
                "event_type": "TaskCreated",
                "entity_type": "Task",
                "task_id": 987_502,
                "payload": {"column_id": 10},
                "user_id": user_id,
                "assignee_id": user_id,
                "project_id": project_2,
                "board_id": board_2,
                "company_id": company_2,
                "occurred_at": "2031-12-07T12:00:00Z",
            }
        )

        for _ in range(2):
            async with session_factory() as session:
                calc = SummaryCalculator(
                    summary_repository=AnalyticsSummaryRepository(session),
                    redis_client=redis_client,
                )
                proj_range = await calc.calculate_project_summary(
                    project_2,
                    period_start=day_1,
                    period_end=day_2,
                    use_cache=False,
                    persist=True,
                )
                board_range = await calc.calculate_board_summary(
                    board_2,
                    period_start=day_1,
                    period_end=day_2,
                    use_cache=False,
                    persist=True,
                )
                comp_range = await calc.calculate_company_summary(
                    company_2,
                    period_start=day_1,
                    period_end=day_2,
                    use_cache=False,
                    persist=True,
                )
                sys_range = await calc.calculate_system_summary(
                    period_start=day_1,
                    period_end=day_2,
                    use_cache=False,
                    persist=True,
                )
                await session.commit()

                assert proj_range.total_tasks == 1
                assert board_range.total_tasks == 1
                assert comp_range.total_tasks == 1
                assert sys_range.total_tasks == 1

                proj_all_calc = await calc.calculate_project_summary(project_2, use_cache=False)
                board_all_calc = await calc.calculate_board_summary(board_2, use_cache=False)
                comp_all_calc = await calc.calculate_company_summary(company_2, use_cache=False)
                sys_all_calc = await calc.calculate_system_summary(use_cache=False)
                assert proj_all_calc.total_tasks == 1
                assert board_all_calc.total_tasks == 1
                assert comp_all_calc.total_tasks == 1
                assert sys_all_calc.total_tasks == baseline_sys + 1

            proj_range_api = await fetch_project_summary(project_2, day_1, day_2)
            proj_all_api = await fetch_project_summary(project_2, None, None)
            board_range_api = await fetch_board_summary(board_2, day_1, day_2)
            board_all_api = await fetch_board_summary(board_2, None, None)
            assert proj_range_api.totalTasks == 1
            assert proj_all_api.totalTasks == 1
            assert board_range_api.totalTasks == 1
            assert board_all_api.totalTasks == 1

            async with session_factory() as session:
                comp_range_api = await fetch_company_summary(
                    session,
                    company_id=company_2,
                    company_name="RangeCo",
                    members=[],
                    period_start=day_1,
                    period_end=day_2,
                )
                comp_all_api = await fetch_company_summary(
                    session,
                    company_id=company_2,
                    company_name="RangeCo",
                    members=[],
                    period_start=None,
                    period_end=None,
                )
                sys_range_api = await fetch_system_summary(
                    session,
                    period_start=day_1,
                    period_end=day_2,
                )
                sys_all_api = await fetch_system_summary(
                    session,
                    period_start=None,
                    period_end=None,
                )
                assert comp_range_api.totalTasks == 1
                assert comp_all_api.totalTasks == 1
                assert sys_range_api.totalTasks == 1
                assert sys_all_api.totalTasks == baseline_sys + 1
    finally:
        for scope_type, scope_id in (
            ("user", user_id),
            ("project", project_1),
            ("board", board_1),
            ("company", company_1),
            ("project", project_2),
            ("board", board_2),
            ("company", company_2),
            ("system", 0),
        ):
            await redis_client.invalidate_by_pattern(f"analytics:summary:{scope_type}:{scope_id}:*")
        await redis_client.close()

        task_load_keys = [_dedup_key_and_bucket(eid)[0] for eid in event_ids]
        summary_keys = [_summary_dedup_key_and_bucket(eid)[0] for eid in event_ids]
        async with session_factory() as cleanup:
            await cleanup.execute(
                delete(TaskDwellTimeModel).where(
                    TaskDwellTimeModel.project_id.in_([project_1, project_2])
                )
            )
            await cleanup.execute(
                delete(UserTaskLoadModel).where(UserTaskLoadModel.user_id == user_id)
            )
            await cleanup.execute(
                delete(KtuRecordModel).where(KtuRecordModel.project_id.in_([project_1, project_2]))
            )
            await cleanup.execute(
                delete(AnalyticsSummaryModel).where(
                    (
                        (AnalyticsSummaryModel.scope_type == "project")
                        & AnalyticsSummaryModel.scope_id.in_([project_1, project_2])
                    )
                    | (
                        (AnalyticsSummaryModel.scope_type == "board")
                        & AnalyticsSummaryModel.scope_id.in_([board_1, board_2])
                    )
                    | (
                        (AnalyticsSummaryModel.scope_type == "company")
                        & AnalyticsSummaryModel.scope_id.in_([company_1, company_2])
                    )
                    | (
                        (AnalyticsSummaryModel.scope_type == "user")
                        & (AnalyticsSummaryModel.scope_id == user_id)
                    )
                    | (
                        (AnalyticsSummaryModel.scope_type == "system")
                        & (AnalyticsSummaryModel.scope_id == 0)
                        & (
                            AnalyticsSummaryModel.period_start.in_([day_1, day_2])
                            | (
                                AnalyticsSummaryModel.period_start.is_(None)
                                & AnalyticsSummaryModel.period_end.is_(None)
                            )
                        )
                    )
                    | (
                        (AnalyticsSummaryModel.period_start == _DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.period_end == _DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.metric_key.in_(task_load_keys))
                    )
                    | (
                        (AnalyticsSummaryModel.period_start == _SUMMARY_DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.period_end == _SUMMARY_DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.metric_key.in_(summary_keys))
                    )
                )
            )
            await cleanup.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_integration_summary_parallel_events_and_dedup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = 988_001
    project_id = 988_101
    board_id = 988_201
    company_id = 988_301
    event_day = dt.date(2031, 12, 11)
    event_ids = [f"evt-parallel-{i}" for i in range(10)]
    task_ids = [988_500 + i for i in range(10)]

    monkeypatch.setenv("MYSQL_DSN", MYSQL_DSN)
    monkeypatch.setenv("DATABASE_URL", MYSQL_DSN)

    engine = create_async_engine(MYSQL_DSN, pool_pre_ping=True, pool_size=15, max_overflow=15)
    session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    redis_client = RedisClient(redis_url=REDIS_URL, default_cache_ttl=120)
    await redis_client.connect()

    try:
        processor = build_default_event_processor(
            engine, php_client=_make_empty_php_client(), redis_client=redis_client
        )
        events = [
            {
                "event_id": event_ids[i],
                "event_type": "TaskCreated",
                "entity_type": "Task",
                "task_id": task_ids[i],
                "payload": {"column_id": 10},
                "user_id": user_id,
                "assignee_id": user_id,
                "project_id": project_id,
                "board_id": board_id,
                "company_id": company_id,
                "occurred_at": f"2031-12-11T10:{i:02d}:00Z",
            }
            for i in range(10)
        ]

        first_results = await asyncio.gather(
            *(processor.process_event(ev) for ev in events),
            return_exceptions=True,
        )
        for res in first_results:
            if isinstance(res, BaseException):
                raise res
        second_results = await asyncio.gather(
            *(processor.process_event(ev) for ev in events),
            return_exceptions=True,
        )
        for res in second_results:
            if isinstance(res, BaseException):
                raise res

        async with session_factory() as session:
            calc = SummaryCalculator(
                summary_repository=AnalyticsSummaryRepository(session),
                redis_client=redis_client,
            )
            proj_fresh = await calc.calculate_project_summary(project_id, use_cache=False)
            proj_cached = await calc.calculate_project_summary(project_id, use_cache=True)

            assert proj_fresh.total_actions == 10
            assert proj_fresh.total_tasks == 10
            assert proj_fresh.active_tasks == 10
            assert proj_cached.total_actions == 10
            assert proj_cached.total_tasks == 10

        proj_api = await fetch_project_summary(project_id, event_day, event_day)
        assert proj_api.totalTasks == 10
        assert proj_api.activeTasks == 10
    finally:
        for scope_type, scope_id in (
            ("user", user_id),
            ("project", project_id),
            ("board", board_id),
            ("company", company_id),
            ("system", 0),
        ):
            await redis_client.invalidate_by_pattern(f"analytics:summary:{scope_type}:{scope_id}:*")
        await redis_client.close()

        task_load_keys = [_dedup_key_and_bucket(eid)[0] for eid in event_ids]
        summary_keys = [_summary_dedup_key_and_bucket(eid)[0] for eid in event_ids]
        async with session_factory() as cleanup:
            await cleanup.execute(
                delete(UserTaskLoadModel).where(UserTaskLoadModel.user_id == user_id)
            )
            await cleanup.execute(
                delete(AnalyticsSummaryModel).where(AnalyticsSummaryModel.period_start == event_day)
            )
            await cleanup.execute(
                delete(AnalyticsSummaryModel).where(
                    (
                        (AnalyticsSummaryModel.period_start == _DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.metric_key.in_(task_load_keys))
                    )
                    | (
                        (AnalyticsSummaryModel.period_start == _SUMMARY_DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.metric_key.in_(summary_keys))
                    )
                    | (
                        (AnalyticsSummaryModel.period_start == _TASK_STATE_MARKER_DATE)
                        & (AnalyticsSummaryModel.scope_id.in_(task_ids))
                    )
                )
            )
            await cleanup.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_integration_summary_creator_vs_assignee_and_deleted_tasks_and_final_col(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    creator_id = 993_501
    assignee_id = 993_502
    project_id = 993_101
    board_id = 993_201
    company_id = 993_301
    task_id = 993_401
    event_day = dt.date(2031, 12, 12)
    event_ids = [
        "evt-rev5-create",
        "evt-rev5-move-final",
        "evt-rev5-move-back",
        "evt-rev5-move-final-2",
        "evt-rev5-delete",
        "evt-rev5-restore",
    ]

    monkeypatch.setenv("MYSQL_DSN", MYSQL_DSN)
    monkeypatch.setenv("DATABASE_URL", MYSQL_DSN)

    engine = create_async_engine(MYSQL_DSN, pool_pre_ping=True)
    session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    redis_client = RedisClient(redis_url=REDIS_URL, default_cache_ttl=120)
    await redis_client.connect()

    php_mock = AsyncMock()
    php_mock.get_board_columns.return_value = [
        {"id": 10, "name": "To Do", "isFinal": False},
        {"id": 20, "name": "In Progress", "isFinal": False},
        {"id": 99, "name": "Done", "isFinal": True},
    ]

    try:
        processor = build_default_event_processor(
            engine,
            php_client=php_mock,
            redis_client=redis_client,
        )

        await processor.process_event(
            {
                "event_id": event_ids[0],
                "event_type": "TaskCreated",
                "entity_type": "Task",
                "task_id": task_id,
                "user_id": creator_id,
                "assignee_id": assignee_id,
                "project_id": project_id,
                "board_id": board_id,
                "company_id": company_id,
                "payload": {"column_id": 10},
                "occurred_at": "2031-12-12T09:00:00Z",
            }
        )

        async with session_factory() as session:
            calc = SummaryCalculator(
                summary_repository=AnalyticsSummaryRepository(session),
                task_load_repository=UserTaskLoadRepository(session),
                redis_client=redis_client,
            )
            creator_cached = await calc.calculate_user_summary(creator_id, use_cache=True)
            creator_fresh = await calc.calculate_user_summary(creator_id, use_cache=False)
            assignee_cached = await calc.calculate_user_summary(assignee_id, use_cache=True)
            assignee_fresh = await calc.calculate_user_summary(assignee_id, use_cache=False)

            assert (creator_cached.total_actions, creator_cached.total_tasks) == (1, 0)
            assert (creator_fresh.total_actions, creator_fresh.total_tasks) == (1, 0)
            assert (assignee_cached.total_actions, assignee_cached.total_tasks) == (0, 1)
            assert (assignee_fresh.total_actions, assignee_fresh.total_tasks) == (0, 1)

        await processor.process_event(
            {
                "event_id": event_ids[1],
                "event_type": "TaskMovedToColumn",
                "entity_type": "Task",
                "task_id": task_id,
                "user_id": creator_id,
                "assignee_id": assignee_id,
                "project_id": project_id,
                "board_id": board_id,
                "company_id": company_id,
                "payload": {"oldColumnId": 10, "newColumnId": 99},
                "occurred_at": "2031-12-12T10:00:00Z",
            }
        )

        async with session_factory() as session:
            calc = SummaryCalculator(
                summary_repository=AnalyticsSummaryRepository(session),
                redis_client=redis_client,
            )
            proj_after_final = await calc.calculate_project_summary(project_id, use_cache=True)
            assert proj_after_final.completed_tasks == 1
            assert proj_after_final.active_tasks == 0
            assert proj_after_final.conversion_rate == 100.0
            assert proj_after_final.avg_task_lifetime_seconds == 3600.0

        await processor.process_event(
            {
                "event_id": event_ids[2],
                "event_type": "TaskMovedToColumn",
                "entity_type": "Task",
                "task_id": task_id,
                "user_id": creator_id,
                "assignee_id": assignee_id,
                "project_id": project_id,
                "board_id": board_id,
                "company_id": company_id,
                "payload": {"oldColumnId": 99, "newColumnId": 10},
                "occurred_at": "2031-12-12T10:30:00Z",
            }
        )

        async with session_factory() as session:
            calc = SummaryCalculator(
                summary_repository=AnalyticsSummaryRepository(session),
                redis_client=redis_client,
            )
            proj_after_back = await calc.calculate_project_summary(project_id, use_cache=True)
            assert proj_after_back.completed_tasks == 0
            assert proj_after_back.active_tasks == 1
            assert proj_after_back.conversion_rate == 0.0
            assert proj_after_back.avg_task_lifetime_seconds is None

        await processor.process_event(
            {
                "event_id": event_ids[3],
                "event_type": "TaskMovedToColumn",
                "entity_type": "Task",
                "task_id": task_id,
                "user_id": creator_id,
                "assignee_id": assignee_id,
                "project_id": project_id,
                "board_id": board_id,
                "company_id": company_id,
                "payload": {"oldColumnId": 10, "newColumnId": 99},
                "occurred_at": "2031-12-12T11:00:00Z",
            }
        )
        await processor.process_event(
            {
                "event_id": event_ids[4],
                "event_type": "TaskSoftDeleted",
                "task_id": task_id,
                "user_id": creator_id,
                "project_id": project_id,
                "board_id": board_id,
                "company_id": company_id,
                "occurred_at": "2031-12-12T11:30:00Z",
            }
        )

        proj_deleted_api = await fetch_project_summary(project_id, None, None)
        board_deleted_api = await fetch_board_summary(board_id, None, None)
        assert (
            proj_deleted_api.totalTasks,
            proj_deleted_api.activeTasks,
            proj_deleted_api.completedTasks,
            proj_deleted_api.deletedTasks,
        ) == (0, 0, 0, 1)
        assert (
            board_deleted_api.totalTasks,
            board_deleted_api.activeTasks,
            board_deleted_api.completedTasks,
            board_deleted_api.deletedTasks,
        ) == (0, 0, 0, 1)

        async with session_factory() as session:
            calc = SummaryCalculator(
                summary_repository=AnalyticsSummaryRepository(session),
                redis_client=redis_client,
            )
            assignee_after_del = await calc.calculate_user_summary(assignee_id, use_cache=True)
            assert (
                assignee_after_del.total_tasks,
                assignee_after_del.completed_tasks,
                assignee_after_del.deleted_tasks,
            ) == (0, 0, 1)

        await processor.process_event(
            {
                "event_id": event_ids[5],
                "event_type": "TaskRestored",
                "task_id": task_id,
                "user_id": creator_id,
                "project_id": project_id,
                "board_id": board_id,
                "company_id": company_id,
                "occurred_at": "2031-12-12T12:00:00Z",
            }
        )

        proj_restored_api = await fetch_project_summary(project_id, None, None)
        assert (
            proj_restored_api.totalTasks,
            proj_restored_api.activeTasks,
            proj_restored_api.completedTasks,
            proj_restored_api.deletedTasks,
            proj_restored_api.avgTaskLifetimeSeconds,
        ) == (1, 0, 1, 0, 7200)
    finally:
        for scope_type, scope_id in (
            ("user", creator_id),
            ("user", assignee_id),
            ("project", project_id),
            ("board", board_id),
            ("company", company_id),
            ("system", 0),
        ):
            await redis_client.invalidate_by_pattern(f"analytics:summary:{scope_type}:{scope_id}:*")
        await redis_client.close()

        task_load_keys = [_dedup_key_and_bucket(eid)[0] for eid in event_ids]
        summary_keys = [_summary_dedup_key_and_bucket(eid)[0] for eid in event_ids]
        async with session_factory() as cleanup:
            await cleanup.execute(
                delete(TaskDwellTimeModel).where(TaskDwellTimeModel.project_id == project_id)
            )
            await cleanup.execute(
                delete(UserTaskLoadModel).where(
                    UserTaskLoadModel.user_id.in_([creator_id, assignee_id])
                )
            )
            await cleanup.execute(
                delete(AnalyticsSummaryModel).where(AnalyticsSummaryModel.period_start == event_day)
            )
            await cleanup.execute(
                delete(AnalyticsSummaryModel).where(
                    (
                        (AnalyticsSummaryModel.period_start == _DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.metric_key.in_(task_load_keys))
                    )
                    | (
                        (AnalyticsSummaryModel.period_start == _SUMMARY_DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.metric_key.in_(summary_keys))
                    )
                    | (
                        (AnalyticsSummaryModel.period_start == _TASK_STATE_MARKER_DATE)
                        & (AnalyticsSummaryModel.scope_id == task_id)
                    )
                )
            )
            await cleanup.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_integration_summary_avg_task_lifetime_all_cases_and_weighted_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = 994_001
    proj_1 = 994_101
    board_1 = 994_201
    proj_2 = 994_102
    board_2 = 994_202
    day_1 = dt.date(2031, 12, 13)
    day_2 = dt.date(2031, 12, 14)
    task_ids = [994_501, 994_502, 994_503, 994_504, 994_505]
    event_ids = [f"evt-lt-{i}" for i in range(11)]

    monkeypatch.setenv("MYSQL_DSN", MYSQL_DSN)
    monkeypatch.setenv("DATABASE_URL", MYSQL_DSN)

    engine = create_async_engine(MYSQL_DSN, pool_pre_ping=True)
    session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    try:
        processor = build_default_event_processor(engine, php_client=_make_empty_php_client())

        await processor.process_event(
            {
                "event_id": event_ids[0],
                "event_type": "TaskCreated",
                "entity_type": "Task",
                "task_id": task_ids[0],
                "user_id": user_id,
                "assignedTo": user_id,
                "project_id": proj_1,
                "board_id": board_1,
                "payload": {"column_id": 10},
                "occurred_at": "2031-12-13T09:00:00Z",
            }
        )
        await processor.process_event(
            {
                "event_id": event_ids[1],
                "event_type": "TaskMovedToColumn",
                "entity_type": "Task",
                "task_id": task_ids[0],
                "user_id": user_id,
                "project_id": proj_1,
                "board_id": board_1,
                "payload": {"oldColumnId": 10, "newColumnId": 20},
                "occurred_at": "2031-12-13T10:00:00Z",
            }
        )
        async with session_factory() as session:
            calc = SummaryCalculator(summary_repository=AnalyticsSummaryRepository(session))
            p1_open = await calc.calculate_project_summary(proj_1, use_cache=False)
            assert p1_open.avg_task_lifetime_seconds is None
            dwell_stats = await TaskDwellTimeRepository(session).get_average_by_column(
                project_id=proj_1
            )
            dwell_by_col = {item.column_id: item.avg_dwell_seconds for item in dwell_stats}
            assert dwell_by_col[10] == pytest.approx(3600.0)
        assert (await fetch_project_summary(proj_1, None, None)).avgTaskLifetimeSeconds is None

        await processor.process_event(
            {
                "event_id": event_ids[2],
                "event_type": "TaskMovedToColumn",
                "entity_type": "Task",
                "payload": {"oldColumnId": 10, "newColumnId": 99},
                "was_final": False,
                "is_final": True,
                "task_id": task_ids[0],
                "user_id": user_id,
                "project_id": proj_1,
                "board_id": board_1,
                "occurred_at": "2031-12-13T11:00:00Z",
            }
        )
        assert (await fetch_project_summary(proj_1, None, None)).avgTaskLifetimeSeconds == 7200

        await processor.process_event(
            {
                "event_id": event_ids[3],
                "event_type": "TaskCreated",
                "entity_type": "Task",
                "task_id": task_ids[1],
                "payload": {"column_id": 10},
                "user_id": user_id,
                "assignedTo": user_id,
                "project_id": proj_1,
                "board_id": board_1,
                "occurred_at": "2031-12-13T09:00:00Z",
            }
        )
        await processor.process_event(
            {
                "event_id": event_ids[4],
                "event_type": "TaskMovedToColumn",
                "entity_type": "Task",
                "payload": {"oldColumnId": 10, "newColumnId": 99},
                "was_final": False,
                "is_final": True,
                "task_id": task_ids[1],
                "user_id": user_id,
                "project_id": proj_1,
                "board_id": board_1,
                "occurred_at": "2031-12-13T11:00:00Z",
            }
        )
        assert (await fetch_project_summary(proj_1, None, None)).avgTaskLifetimeSeconds == 7200

        await processor.process_event(
            {
                "event_id": event_ids[5],
                "event_type": "TaskCreated",
                "entity_type": "Task",
                "task_id": task_ids[2],
                "payload": {"column_id": 10},
                "user_id": user_id,
                "assignedTo": user_id,
                "project_id": proj_2,
                "board_id": board_2,
                "occurred_at": "2031-12-13T09:00:00Z",
            }
        )
        await processor.process_event(
            {
                "event_id": event_ids[6],
                "event_type": "TaskMovedToColumn",
                "entity_type": "Task",
                "payload": {"oldColumnId": 10, "newColumnId": 99},
                "was_final": False,
                "is_final": True,
                "task_id": task_ids[2],
                "user_id": user_id,
                "project_id": proj_2,
                "board_id": board_2,
                "occurred_at": "2031-12-13T10:00:00Z",
            }
        )
        await processor.process_event(
            {
                "event_id": event_ids[7],
                "event_type": "TaskCreated",
                "entity_type": "Task",
                "task_id": task_ids[3],
                "payload": {"column_id": 10},
                "user_id": user_id,
                "assignedTo": user_id,
                "project_id": proj_2,
                "board_id": board_2,
                "occurred_at": "2031-12-14T00:00:00Z",
            }
        )
        await processor.process_event(
            {
                "event_id": event_ids[8],
                "event_type": "TaskMovedToColumn",
                "entity_type": "Task",
                "payload": {"oldColumnId": 10, "newColumnId": 99},
                "was_final": False,
                "is_final": True,
                "task_id": task_ids[3],
                "user_id": user_id,
                "project_id": proj_2,
                "board_id": board_2,
                "occurred_at": "2031-12-14T10:00:00Z",
            }
        )
        await processor.process_event(
            {
                "event_id": event_ids[9],
                "event_type": "TaskCreated",
                "entity_type": "Task",
                "task_id": task_ids[4],
                "payload": {"column_id": 10},
                "user_id": user_id,
                "assignedTo": user_id,
                "project_id": proj_2,
                "board_id": board_2,
                "occurred_at": "2031-12-14T00:00:00Z",
            }
        )
        await processor.process_event(
            {
                "event_id": event_ids[10],
                "event_type": "TaskMovedToColumn",
                "entity_type": "Task",
                "payload": {"oldColumnId": 10, "newColumnId": 99},
                "was_final": False,
                "is_final": True,
                "task_id": task_ids[4],
                "user_id": user_id,
                "project_id": proj_2,
                "board_id": board_2,
                "occurred_at": "2031-12-14T10:00:00Z",
            }
        )

        async with session_factory() as session:
            calc = SummaryCalculator(summary_repository=AnalyticsSummaryRepository(session))
            p2_calc = await calc.calculate_project_summary(proj_2, use_cache=False)
            b2_calc = await calc.calculate_board_summary(board_2, use_cache=False)
            assert p2_calc.avg_task_lifetime_seconds == 25200.0
            assert b2_calc.avg_task_lifetime_seconds == 25200.0

        p2_api = await fetch_project_summary(proj_2, None, None)
        b2_api = await fetch_board_summary(board_2, None, None)
        assert p2_api.avgTaskLifetimeSeconds == 25200
        assert b2_api.avgTaskLifetimeSeconds == 25200
    finally:
        task_load_keys = [_dedup_key_and_bucket(eid)[0] for eid in event_ids]
        summary_keys = [_summary_dedup_key_and_bucket(eid)[0] for eid in event_ids]
        async with session_factory() as cleanup:
            await cleanup.execute(
                delete(TaskDwellTimeModel).where(
                    TaskDwellTimeModel.project_id.in_([proj_1, proj_2])
                )
            )
            await cleanup.execute(
                delete(UserTaskLoadModel).where(UserTaskLoadModel.user_id == user_id)
            )
            await cleanup.execute(
                delete(KtuRecordModel).where(KtuRecordModel.project_id.in_([proj_1, proj_2]))
            )
            await cleanup.execute(
                delete(AnalyticsSummaryModel).where(
                    AnalyticsSummaryModel.period_start.in_([day_1, day_2])
                    | (
                        (AnalyticsSummaryModel.period_start == _DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.metric_key.in_(task_load_keys))
                    )
                    | (
                        (AnalyticsSummaryModel.period_start == _SUMMARY_DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.metric_key.in_(summary_keys))
                    )
                    | (
                        (AnalyticsSummaryModel.period_start == _TASK_STATE_MARKER_DATE)
                        & (AnalyticsSummaryModel.scope_id.in_(task_ids))
                    )
                )
            )
            await cleanup.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_integration_summary_task_moved_php_error_retry_and_worker_ack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream = f"test:summary:php-retry:{uuid.uuid4().hex}"
    group = "test-summary-php-retry-group"
    user_id = 995_001
    project_id = 995_101
    board_id = 995_201
    company_id = 995_301
    task_id = 995_401
    direct_task_id = 995_402
    event_day = dt.date(2031, 12, 15)
    create_event_id = "evt-php-retry-create"
    move_event_id = "evt-php-retry-move"
    direct_create_id = "evt-php-retry-direct-create"
    direct_move_id = "evt-php-retry-direct-move"
    event_ids = [create_event_id, move_event_id, direct_create_id, direct_move_id]

    monkeypatch.setenv("MYSQL_DSN", MYSQL_DSN)
    monkeypatch.setenv("DATABASE_URL", MYSQL_DSN)

    engine = create_async_engine(MYSQL_DSN, pool_pre_ping=True)
    session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    seed_client = RedisClient(REDIS_URL, stream_name=stream, consumer_group=group)
    worker_client_1 = RedisClient(REDIS_URL, stream_name=stream, consumer_group=group)
    worker_client_2 = RedisClient(REDIS_URL, stream_name=stream, consumer_group=group)
    cache_client = RedisClient(redis_url=REDIS_URL, default_cache_ttl=120)

    php_available = False
    failed_once = asyncio.Event()

    async def get_board_columns_side_effect(
        _board_id: int,
        token: str | None = None,
    ) -> list[dict[str, Any]]:
        if not php_available:
            failed_once.set()
            raise PHPClientError("PHP API temporarily unavailable")
        return [
            {"id": 10, "name": "To Do", "isFinal": False},
            {"id": 99, "name": "Done", "isFinal": True},
        ]

    php_mock = AsyncMock()
    php_mock.get_board_columns.side_effect = get_board_columns_side_effect

    worker_1: AnalyticsWorker | None = None
    worker_2: AnalyticsWorker | None = None
    worker_task_1: asyncio.Task[None] | None = None
    worker_task_2: asyncio.Task[None] | None = None

    await seed_client.connect()
    await cache_client.connect()

    try:
        await seed_client.ensure_consumer_group()
        processor = build_default_event_processor(
            engine,
            php_client=php_mock,
            redis_client=cache_client,
        )

        create_event = {
            "event_id": create_event_id,
            "event_type": "TaskCreated",
            "entity_type": "Task",
            "task_id": task_id,
            "payload": {"column_id": 10},
            "user_id": user_id,
            "assignee_id": user_id,
            "project_id": project_id,
            "board_id": board_id,
            "company_id": company_id,
            "occurred_at": "2031-12-15T09:00:00Z",
        }
        move_event = {
            "event_id": move_event_id,
            "event_type": "TaskMovedToColumn",
            "entity_type": "Task",
            "task_id": task_id,
            "user_id": user_id,
            "assignee_id": user_id,
            "project_id": project_id,
            "board_id": board_id,
            "company_id": company_id,
            "payload": {"oldColumnId": 10, "newColumnId": 99},
            "occurred_at": "2031-12-15T10:00:00Z",
        }

        await seed_client.publish_event(create_event)

        worker_1 = AnalyticsWorker(
            redis_client=worker_client_1,
            event_processor=processor,
            consumer_name="php-retry-worker-1",
            batch_size=10,
            block_ms=50,
            reclaim_idle_ms=60_000,
            base_backoff=0.05,
            max_backoff=0.05,
        )
        worker_task_1 = asyncio.create_task(worker_1.run())

        deadline = asyncio.get_running_loop().time() + 5.0
        while asyncio.get_running_loop().time() < deadline:
            groups = await seed_client._get_client().xinfo_groups(stream)
            g = next((item for item in groups if item["name"] == group), None)
            if g is not None and (g.get("entries-read") or 0) >= 1 and g["pending"] == 0:
                break
            await asyncio.sleep(0.05)

        await seed_client.publish_event(move_event)
        await asyncio.wait_for(failed_once.wait(), timeout=5.0)
        await asyncio.sleep(0.05)

        worker_1.request_shutdown()
        await asyncio.wait_for(worker_task_1, timeout=5.0)
        worker_task_1 = None

        pending_before_recovery = await seed_client._get_client().xpending(stream, group)
        assert pending_before_recovery["pending"] == 1

        async with session_factory() as session:
            calc = SummaryCalculator(
                summary_repository=AnalyticsSummaryRepository(session),
                redis_client=cache_client,
            )
            proj_before = await calc.calculate_project_summary(project_id, use_cache=False)
            assert proj_before.total_tasks == 1
            assert proj_before.active_tasks == 1
            assert proj_before.completed_tasks == 0
            assert proj_before.conversion_rate == 0.0
            assert proj_before.total_actions == 1

            loads_before = await UserTaskLoadRepository(session).get_dynamics(
                user_id=user_id,
                project_id=project_id,
                period_start=event_day,
                period_end=event_day,
            )
            assert len(loads_before) == 1
            assert (
                loads_before[0].total_tasks,
                loads_before[0].active_tasks,
                loads_before[0].completed_tasks,
            ) == (1, 1, 0)

            move_summary_key, move_summary_bucket = _summary_dedup_key_and_bucket(move_event_id)
            summary_markers = await AnalyticsSummaryRepository(session).get_summary(
                scope_type="system",
                scope_id=move_summary_bucket,
                period_start=_SUMMARY_DEDUP_MARKER_DATE,
                period_end=_SUMMARY_DEDUP_MARKER_DATE,
            )
            assert not any(row.metric_key == move_summary_key for row in summary_markers)

            move_tl_key, move_tl_bucket = _dedup_key_and_bucket(move_event_id)
            tl_markers = await AnalyticsSummaryRepository(session).get_summary(
                scope_type="system",
                scope_id=move_tl_bucket,
                period_start=_DEDUP_MARKER_DATE,
                period_end=_DEDUP_MARKER_DATE,
            )
            assert not any(row.metric_key == move_tl_key for row in tl_markers)

        php_available = True
        await asyncio.sleep(0.1)

        worker_2 = AnalyticsWorker(
            redis_client=worker_client_2,
            event_processor=processor,
            consumer_name="php-retry-worker-2",
            batch_size=10,
            block_ms=50,
            reclaim_idle_ms=50,
            base_backoff=0.05,
            max_backoff=0.05,
        )
        worker_task_2 = asyncio.create_task(worker_2.run())

        deadline = asyncio.get_running_loop().time() + 5.0
        while asyncio.get_running_loop().time() < deadline:
            pending_info = await seed_client._get_client().xpending(stream, group)
            if pending_info["pending"] == 0:
                break
            await asyncio.sleep(0.05)

        worker_2.request_shutdown()
        await asyncio.wait_for(worker_task_2, timeout=5.0)
        worker_task_2 = None

        pending_after_recovery = await seed_client._get_client().xpending(stream, group)
        assert pending_after_recovery["pending"] == 0

        await processor.process_event(move_event)

        async with session_factory() as session:
            calc = SummaryCalculator(
                summary_repository=AnalyticsSummaryRepository(session),
                redis_client=cache_client,
            )
            proj_fresh = await calc.calculate_project_summary(project_id, use_cache=False)
            proj_cached = await calc.calculate_project_summary(project_id, use_cache=True)
            board_fresh = await calc.calculate_board_summary(board_id, use_cache=False)

            assert (
                proj_fresh.total_tasks,
                proj_fresh.active_tasks,
                proj_fresh.completed_tasks,
                proj_fresh.conversion_rate,
                proj_fresh.total_actions,
                proj_fresh.avg_task_lifetime_seconds,
            ) == (1, 0, 1, 100.0, 2, 3600.0)
            assert proj_cached == proj_fresh
            assert (
                board_fresh.total_tasks,
                board_fresh.active_tasks,
                board_fresh.completed_tasks,
                board_fresh.conversion_rate,
                board_fresh.avg_task_lifetime_seconds,
            ) == (1, 0, 1, 100.0, 3600.0)

            loads_after = await UserTaskLoadRepository(session).get_dynamics(
                user_id=user_id,
                project_id=project_id,
                period_start=event_day,
                period_end=event_day,
            )
            assert len(loads_after) == 1
            assert (
                loads_after[0].total_tasks,
                loads_after[0].active_tasks,
                loads_after[0].completed_tasks,
            ) == (1, 0, 1)

        proj_api = await fetch_project_summary(project_id, None, None)
        board_api = await fetch_board_summary(board_id, None, None)
        assert (
            proj_api.totalTasks,
            proj_api.activeTasks,
            proj_api.completedTasks,
            proj_api.conversionRate,
            proj_api.avgTaskLifetimeSeconds,
        ) == (1, 0, 1, 100.0, 3600)
        assert (
            board_api.totalTasks,
            board_api.activeTasks,
            board_api.completedTasks,
            board_api.conversionRate,
            board_api.avgTaskLifetimeSeconds,
        ) == (1, 0, 1, 100.0, 3600)

        async with session_factory() as session:
            direct_calc = SummaryCalculator(
                summary_repository=AnalyticsSummaryRepository(session),
                php_client=php_mock,
            )
            await direct_calc.handle_event(
                {
                    "event_id": direct_create_id,
                    "event_type": "TaskCreated",
                    "entity_type": "Task",
                    "task_id": direct_task_id,
                    "user_id": user_id,
                    "project_id": project_id,
                    "board_id": board_id,
                    "payload": {"column_id": 10},
                    "occurred_at": "2031-12-15T11:00:00Z",
                },
                refresh_cache=False,
            )

        php_available = False
        direct_move = {
            "event_id": direct_move_id,
            "event_type": "TaskMovedToColumn",
            "entity_type": "Task",
            "task_id": direct_task_id,
            "user_id": user_id,
            "project_id": project_id,
            "board_id": board_id,
            "payload": {"oldColumnId": 10, "newColumnId": 99},
            "occurred_at": "2031-12-15T12:00:00Z",
        }
        async with session_factory() as session:
            direct_calc = SummaryCalculator(
                summary_repository=AnalyticsSummaryRepository(session),
                php_client=php_mock,
            )
            with pytest.raises(PHPClientError):
                await direct_calc.handle_event(direct_move, refresh_cache=False)

        php_available = True
        async with session_factory() as session:
            direct_calc = SummaryCalculator(
                summary_repository=AnalyticsSummaryRepository(session),
                php_client=php_mock,
            )
            await direct_calc.handle_event(direct_move, refresh_cache=False)
            await direct_calc.handle_event(direct_move, refresh_cache=False)
            proj_final = await direct_calc.calculate_project_summary(project_id, use_cache=False)
            assert (
                proj_final.total_tasks,
                proj_final.active_tasks,
                proj_final.completed_tasks,
                proj_final.conversion_rate,
                proj_final.total_actions,
            ) == (2, 0, 2, 100.0, 4)
    finally:
        for task, worker in ((worker_task_1, worker_1), (worker_task_2, worker_2)):
            if task is not None and not task.done():
                if worker is not None:
                    worker.request_shutdown()
                await asyncio.wait_for(task, timeout=5.0)

        await seed_client._get_client().delete(stream)
        await seed_client.close()
        for scope_type, scope_id in (
            ("user", user_id),
            ("project", project_id),
            ("board", board_id),
            ("company", company_id),
            ("system", 0),
        ):
            await cache_client.invalidate_by_pattern(f"analytics:summary:{scope_type}:{scope_id}:*")
        await cache_client.close()

        task_load_keys = [_dedup_key_and_bucket(eid)[0] for eid in event_ids]
        summary_keys = [_summary_dedup_key_and_bucket(eid)[0] for eid in event_ids]
        async with session_factory() as cleanup:
            await cleanup.execute(
                delete(TaskDwellTimeModel).where(TaskDwellTimeModel.project_id == project_id)
            )
            await cleanup.execute(
                delete(UserTaskLoadModel).where(UserTaskLoadModel.user_id == user_id)
            )
            await cleanup.execute(
                delete(AnalyticsSummaryModel).where(AnalyticsSummaryModel.period_start == event_day)
            )
            await cleanup.execute(
                delete(AnalyticsSummaryModel).where(
                    (
                        (AnalyticsSummaryModel.period_start == _DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.metric_key.in_(task_load_keys))
                    )
                    | (
                        (AnalyticsSummaryModel.period_start == _SUMMARY_DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.metric_key.in_(summary_keys))
                    )
                    | (
                        (AnalyticsSummaryModel.period_start == _TASK_STATE_MARKER_DATE)
                        & (AnalyticsSummaryModel.scope_id.in_([task_id, direct_task_id]))
                    )
                )
            )
            await cleanup.commit()
        await engine.dispose()
