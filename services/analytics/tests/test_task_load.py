from __future__ import annotations

import datetime as dt
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.calculators.task_load import (
    _DEDUP_MARKER_DATE,
    TaskLoadCalculator,
    _dedup_key_and_bucket,
)
from app.config import settings
from app.infrastructure.db import AnalyticsSummaryModel, UserTaskLoadModel
from app.infrastructure.redis_client import StreamEvent
from app.infrastructure.repositories import (
    AnalyticsSummaryRepository,
    UserLoadAverage,
    UserTaskLoadRepository,
)
from app.orchestration.event_processor import build_default_event_processor
from app.worker import AnalyticsWorker

MYSQL_DSN = os.getenv("MYSQL_DSN", settings.mysql_dsn)


def _make_load_row(
    *,
    user_id: int,
    project_id: int | None,
    date: dt.date,
    total: int,
    active: int,
    completed: int,
) -> UserTaskLoadModel:
    return UserTaskLoadModel(
        user_id=user_id,
        project_id=project_id,
        date=date,
        total_tasks=total,
        active_tasks=active,
        completed_tasks=completed,
    )


@pytest.mark.asyncio
async def test_unit_handle_task_events_validation_and_transitions() -> None:
    repo = AsyncMock()
    repo.get_dynamics.return_value = []
    repo.upsert_daily_load.side_effect = lambda **kw: _make_load_row(
        user_id=kw["user_id"],
        project_id=kw["project_id"],
        date=kw["date"],
        total=kw["total_tasks"],
        active=kw["active_tasks"],
        completed=kw["completed_tasks"],
    )

    calc = TaskLoadCalculator(repo, final_column_ids={99})

    await calc.handle_event(
        {
            "event_type": "TaskCreated",
            "assignee_id": 10,
            "project_id": 5,
            "occurred_at": "2031-08-01T10:00:00Z",
        }
    )
    assert repo.upsert_daily_load.await_count == 2
    first_call = repo.upsert_daily_load.await_args_list[0].kwargs
    second_call = repo.upsert_daily_load.await_args_list[1].kwargs
    assert (first_call["project_id"], first_call["total_tasks"], first_call["active_tasks"]) == (
        5,
        1,
        1,
    )
    assert (second_call["project_id"], second_call["total_tasks"], second_call["active_tasks"]) == (
        None,
        1,
        1,
    )

    repo.upsert_daily_load.reset_mock()
    await calc.handle_event(
        {
            "event_type": "TaskMovedToColumn",
            "assignee_id": 10,
            "project_id": 5,
            "old_column_id": 1,
            "new_column_id": 2,
            "occurred_at": "2031-08-01T11:00:00",
        }
    )
    repo.upsert_daily_load.assert_not_awaited()

    repo.get_dynamics.return_value = [
        _make_load_row(
            user_id=10,
            project_id=5,
            date=dt.date(2031, 8, 1),
            total=1,
            active=1,
            completed=0,
        )
    ]
    await calc.handle_event(
        {
            "event_type": "TaskMovedToColumn",
            "assignee_id": 10,
            "project_id": 5,
            "old_column_id": 2,
            "new_column_id": 99,
            "occurred_at": "2031-08-01T12:00:00",
        }
    )
    moved_final_kw = repo.upsert_daily_load.await_args_list[0].kwargs
    assert (
        moved_final_kw["total_tasks"],
        moved_final_kw["active_tasks"],
        moved_final_kw["completed_tasks"],
    ) == (1, 0, 1)

    repo.upsert_daily_load.reset_mock()
    await calc.handle_task_assigned(old_user_id=10, new_user_id=10, project_id=5)
    repo.upsert_daily_load.assert_not_awaited()

    with pytest.raises(ValueError, match="Missing required field: event_type"):
        await calc.handle_event({"user_id": 10})
    with pytest.raises(ValueError, match="Unsupported task_load event"):
        await calc.handle_event({"event_type": "unknown_event", "user_id": 10})
    with pytest.raises(ValueError, match="old_user_id or new_user_id"):
        await calc.handle_task_assigned(old_user_id=None, new_user_id=None)
    with pytest.raises(RuntimeError, match="summary_repository is required"):
        await calc.calculate_user_project_load(10)


@pytest.mark.asyncio
async def test_unit_daily_weekly_dynamics_and_average_load() -> None:
    repo = AsyncMock()
    repo.get_dynamics.return_value = [
        _make_load_row(
            user_id=7, project_id=1, date=dt.date(2031, 8, 4), total=4, active=3, completed=1
        ),
        _make_load_row(
            user_id=7, project_id=1, date=dt.date(2031, 8, 6), total=6, active=5, completed=1
        ),
        _make_load_row(
            user_id=7, project_id=1, date=dt.date(2031, 8, 11), total=8, active=2, completed=6
        ),
    ]
    repo.get_average_load.return_value = UserLoadAverage(
        avg_total_tasks=6.0,
        avg_active_tasks=3.3333,
        avg_completed_tasks=2.6667,
        days_count=3,
    )

    calc = TaskLoadCalculator(repo)
    report = await calc.calculate_dynamics(
        user_id=7,
        project_id=1,
        period_start=dt.date(2031, 8, 1),
        period_end=dt.date(2031, 8, 31),
        granularity="week",
    )

    assert len(report.daily) == 3
    assert len(report.weekly) == 2

    w1, w2 = report.weekly
    assert w1.week_start == dt.date(2031, 8, 4)
    assert w1.week_end == dt.date(2031, 8, 10)
    assert w1.avg_total_tasks == 5.0
    assert w1.avg_active_tasks == 4.0
    assert w1.max_active_tasks == 5
    assert w1.last_total_tasks == 6
    assert w1.days_count == 2

    assert w2.week_start == dt.date(2031, 8, 11)
    assert w2.avg_completed_tasks == 6.0
    assert w2.days_count == 1

    assert report.average.avg_total_tasks == 6.0
    assert report.average.avg_active_tasks == 3.33
    assert report.average.avg_completed_tasks == 2.67
    assert report.average.days_count == 3

    with pytest.raises(ValueError, match="period_start cannot be greater than period_end"):
        await calc.calculate_daily_dynamics(
            7,
            period_start=dt.date(2031, 8, 20),
            period_end=dt.date(2031, 8, 10),
        )
    with pytest.raises(ValueError, match="Unsupported granularity"):
        await calc.calculate_dynamics(7, granularity="month")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_unit_membership_helpers_and_php_client_aggregation() -> None:
    project_dto = TaskLoadCalculator.compute_project_load(
        user_id=42,
        projects=[
            {"id": 1, "isActive": True, "boards": [{"id": 10}, {"id": 11, "deletedAt": "2026"}]},
            {"id": 2, "isActive": True, "boards_count": 3},
            {"id": 3, "status": "archived", "boards_count": 5},
        ],
    )
    assert project_dto.active_projects_count == 2
    assert project_dto.accessible_boards_count == 4
    assert project_dto.project_ids == (1, 2)
    assert project_dto.boards_by_project == {1: 1, 2: 3}

    company_dto = TaskLoadCalculator.compute_company_membership(
        user_id=42,
        memberships=[
            {"company_id": 100, "role": "Owner"},
            {"company_id": 200, "role": "Project Manager"},
            {"company_id": 300, "role": "owner"},
            {"company_id": 400, "role": "member", "deletedAt": "2026-01-01"},
        ],
    )
    assert company_dto.companies_count == 3
    assert company_dto.role_distribution == {"owner": 2, "project_manager": 1}

    php_client = AsyncMock()
    php_client.get_project.side_effect = [
        {"id": 10, "isActive": True},
        {"id": 20, "status": "archived"},
    ]
    php_client.get_project_members.return_value = [{"userId": 42, "isActive": True}]
    php_client.get_project_boards.return_value = [
        {"id": 101},
        {"id": 102},
        {"id": 103, "deletedAt": "2026-01-01T00:00:00Z"},
    ]
    php_client.get_company_members.side_effect = [
        [{"userId": 42, "roleId": 7}],
        [{"userId": 99, "role": "admin"}],
    ]
    php_client.get_role.return_value = {"id": 7, "name": "Admin"}

    calc = TaskLoadCalculator(AsyncMock(), php_client=php_client)
    live_proj = await calc.calculate_project_load_from_php(42, [10, 20])
    assert live_proj.active_projects_count == 1
    assert live_proj.accessible_boards_count == 2

    live_comp = await calc.calculate_company_membership_from_php(42, [500, 501])
    assert live_comp.companies_count == 1
    assert live_comp.role_distribution == {"admin": 1}


@pytest.mark.asyncio
async def test_integration_task_lifecycle_reassignment_and_dynamics_in_mysql() -> None:
    user_a = 981_001
    user_b = 981_002
    project_1 = 981_010
    project_2 = 981_020

    engine = create_async_engine(MYSQL_DSN, pool_pre_ping=True)
    session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    try:
        async with session_factory() as session:
            calc = TaskLoadCalculator(
                repository=UserTaskLoadRepository(session),
                summary_repository=AnalyticsSummaryRepository(session),
                final_column_ids={50},
            )

            await calc.handle_event(
                {
                    "event_type": "TaskCreated",
                    "assignee_id": user_a,
                    "project_id": project_1,
                    "occurred_at": "2031-08-04T09:00:00",
                }
            )
            await calc.handle_event(
                {
                    "event_type": "TaskAssigned",
                    "assignee_id": user_a,
                    "project_id": project_1,
                    "occurred_at": "2031-08-04T10:00:00",
                }
            )
            await calc.handle_event(
                {
                    "event_type": "TaskCreated",
                    "assignee_id": user_a,
                    "project_id": project_2,
                    "occurred_at": "2031-08-04T11:00:00",
                }
            )
            await session.commit()

            await calc.handle_event(
                {
                    "event_type": "TaskMovedToColumn",
                    "assignee_id": user_a,
                    "project_id": project_1,
                    "old_column_id": 10,
                    "new_column_id": 50,
                    "occurred_at": "2031-08-05T10:00:00",
                }
            )
            await calc.handle_event(
                {
                    "event_type": "TaskAssigned",
                    "old_assignee_id": user_a,
                    "new_assignee_id": user_b,
                    "project_id": project_1,
                    "occurred_at": "2031-08-05T12:00:00",
                }
            )
            await session.commit()

            await calc.handle_event(
                {
                    "event_type": "TaskSoftDeleted",
                    "assignee_id": user_b,
                    "project_id": project_1,
                    "occurred_at": "2031-08-11T09:00:00",
                }
            )
            await session.commit()

            deleted_day = await calc.calculate_daily_dynamics(
                user_b,
                project_id=project_1,
                period_start=dt.date(2031, 8, 11),
                period_end=dt.date(2031, 8, 11),
            )
            assert len(deleted_day) == 1
            assert (deleted_day[0].total_tasks, deleted_day[0].active_tasks) == (0, 0)

            await calc.handle_event(
                {
                    "event_type": "TaskRestored",
                    "assignee_id": user_b,
                    "project_id": project_1,
                    "occurred_at": "2031-08-11T15:00:00",
                }
            )
            await session.commit()

            a_proj1 = await calc.calculate_daily_dynamics(
                user_a,
                project_id=project_1,
                period_start=dt.date(2031, 8, 1),
                period_end=dt.date(2031, 8, 31),
            )
            assert [
                (p.date, p.total_tasks, p.active_tasks, p.completed_tasks) for p in a_proj1
            ] == [
                (dt.date(2031, 8, 4), 2, 2, 0),
                (dt.date(2031, 8, 5), 1, 0, 1),
            ]

            a_global = await calc.calculate_daily_dynamics(
                user_a,
                project_id=None,
                period_start=dt.date(2031, 8, 1),
                period_end=dt.date(2031, 8, 31),
            )
            assert [
                (p.date, p.total_tasks, p.active_tasks, p.completed_tasks) for p in a_global
            ] == [
                (dt.date(2031, 8, 4), 3, 3, 0),
                (dt.date(2031, 8, 5), 2, 1, 1),
            ]

            b_report = await calc.calculate_dynamics(
                user_b,
                project_id=project_1,
                period_start=dt.date(2031, 8, 1),
                period_end=dt.date(2031, 8, 31),
                granularity="week",
            )
            assert len(b_report.weekly) == 2
            assert b_report.weekly[0].last_active_tasks == 1
            assert b_report.weekly[1].last_active_tasks == 1
            assert b_report.average.avg_total_tasks == 1.0
            assert b_report.average.avg_active_tasks == 1.0
            assert b_report.average.days_count == 2
    finally:
        async with session_factory() as cleanup:
            await cleanup.execute(
                delete(UserTaskLoadModel).where(UserTaskLoadModel.user_id.in_([user_a, user_b]))
            )
            await cleanup.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_integration_project_and_company_membership_updates_in_mysql() -> None:
    user_id = 981_055
    engine = create_async_engine(MYSQL_DSN, pool_pre_ping=True)
    session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    try:
        async with session_factory() as session:
            calc = TaskLoadCalculator(
                repository=UserTaskLoadRepository(session),
                summary_repository=AnalyticsSummaryRepository(session),
            )

            await calc.handle_event(
                {
                    "event_type": "ProjectMemberAdded",
                    "user_id": user_id,
                    "project_id": 101,
                    "boards_count": 3,
                    "occurred_at": "2031-08-04T10:00:00",
                }
            )
            await calc.handle_event(
                {
                    "event_type": "ProjectMemberAdded",
                    "user_id": user_id,
                    "project_id": 101,
                    "boards_count": 3,
                    "occurred_at": "2031-08-04T10:01:00",
                }
            )
            await calc.handle_event(
                {
                    "event_type": "ProjectMemberAdded",
                    "user_id": user_id,
                    "project_id": 102,
                    "board_ids": [1, 2],
                    "occurred_at": "2031-08-04T10:02:00",
                }
            )

            proj_load = await calc.calculate_user_project_load(user_id)
            assert proj_load.active_projects_count == 2
            assert proj_load.accessible_boards_count == 5
            assert proj_load.project_ids == (101, 102)

            await calc.handle_event(
                {
                    "event_type": "ProjectMemberRemoved",
                    "user_id": user_id,
                    "project_id": 101,
                    "occurred_at": "2031-08-04T11:00:00",
                }
            )
            proj_load_after = await calc.calculate_user_project_load(user_id)
            assert proj_load_after.active_projects_count == 1
            assert proj_load_after.accessible_boards_count == 2
            assert proj_load_after.project_ids == (102,)

            await calc.handle_event(
                {
                    "event_type": "CompanyMemberAdded",
                    "user_id": user_id,
                    "company_id": 201,
                    "role": "Admin",
                    "occurred_at": "2031-08-04T12:00:00",
                }
            )
            await calc.handle_event(
                {
                    "event_type": "CompanyMemberAdded",
                    "user_id": user_id,
                    "company_id": 201,
                    "role": "Admin",
                    "occurred_at": "2031-08-04T12:01:00",
                }
            )
            await calc.handle_event(
                {
                    "event_type": "CompanyMemberAdded",
                    "user_id": user_id,
                    "company_id": 202,
                    "role": "Member",
                    "occurred_at": "2031-08-04T12:02:00",
                }
            )
            await calc.handle_event(
                {
                    "event_type": "CompanyMemberAdded",
                    "user_id": user_id,
                    "company_id": 203,
                    "role": "Admin",
                    "occurred_at": "2031-08-04T12:03:00",
                }
            )

            comp = await calc.calculate_user_company_membership(user_id)
            assert comp.companies_count == 3
            assert comp.role_distribution == {"admin": 2, "member": 1}

            await calc.handle_event(
                {
                    "event_type": "CompanyMemberAdded",
                    "user_id": user_id,
                    "company_id": 202,
                    "role": "Owner",
                    "occurred_at": "2031-08-04T13:00:00",
                }
            )
            comp_reassigned = await calc.calculate_user_company_membership(user_id)
            assert comp_reassigned.companies_count == 3
            assert comp_reassigned.role_distribution == {"admin": 2, "owner": 1}

            await calc.handle_event(
                {
                    "event_type": "CompanyMemberRemoved",
                    "user_id": user_id,
                    "company_id": 201,
                    "occurred_at": "2031-08-04T14:00:00",
                }
            )
            comp_after = await calc.calculate_user_company_membership(user_id)
            assert comp_after.companies_count == 2
            assert comp_after.role_distribution == {"admin": 1, "owner": 1}
    finally:
        async with session_factory() as cleanup:
            await cleanup.execute(
                delete(AnalyticsSummaryModel).where(
                    AnalyticsSummaryModel.scope_type == "user",
                    AnalyticsSummaryModel.scope_id == user_id,
                )
            )
            await cleanup.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_integration_event_processor_project_member_added_fetches_boards_from_php(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = 981_099
    project_1 = 981_101
    project_2 = 981_102
    event_date = dt.date(2031, 8, 15)
    requested_paths: list[str] = []

    boards_by_project: dict[str, list[dict[str, object]]] = {
        f"/project/{project_1}/board": [
            {"id": 1, "name": "Dev", "isActive": True},
            {"id": 2, "name": "QA", "isActive": True},
            {"id": 3, "name": "Archived", "status": "archived"},
            {"id": 4, "name": "Deleted", "deletedAt": "2031-08-01T00:00:00Z"},
        ],
        f"/project/{project_2}/board": [
            {"id": 10, "name": "Backlog"},
            {"id": 11, "name": "Release"},
            {"id": 12, "name": "Support"},
        ],
    }

    class _StubPHPHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requested_paths.append(self.path)
            payload = boards_by_project.get(self.path)
            if payload is None:
                payload = []
            body = json.dumps({"items": payload}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _StubPHPHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("PHP_API_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("PHP_API_VERIFY_SSL", "false")

    engine = create_async_engine(MYSQL_DSN, pool_pre_ping=True)
    session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    try:
        processor = build_default_event_processor(engine)

        executed = await processor.process_event(
            {
                "event_type": "ProjectMemberAdded",
                "user_id": user_id,
                "project_id": project_1,
                "occurred_at": "2031-08-15T10:00:00Z",
            }
        )
        assert executed == ["task_load", "ktu", "summary"]
        assert f"/project/{project_1}/board" in requested_paths

        async with session_factory() as session:
            calc = TaskLoadCalculator(
                repository=UserTaskLoadRepository(session),
                summary_repository=AnalyticsSummaryRepository(session),
            )
            load = await calc.calculate_user_project_load(user_id)
            assert load.active_projects_count == 1
            assert load.accessible_boards_count == 2
            assert load.boards_by_project == {project_1: 2}

        await processor.process_event(
            {
                "event_type": "ProjectMemberAdded",
                "user_id": user_id,
                "project_id": project_2,
                "occurred_at": "2031-08-15T11:00:00Z",
            }
        )
        assert f"/project/{project_2}/board" in requested_paths

        async with session_factory() as session:
            calc = TaskLoadCalculator(
                repository=UserTaskLoadRepository(session),
                summary_repository=AnalyticsSummaryRepository(session),
            )
            load = await calc.calculate_user_project_load(user_id)
            assert load.active_projects_count == 2
            assert load.accessible_boards_count == 5
            assert load.boards_by_project == {project_1: 2, project_2: 3}

        await processor.process_event(
            {
                "event_type": "ProjectMemberRemoved",
                "user_id": user_id,
                "project_id": project_1,
                "occurred_at": "2031-08-15T12:00:00Z",
            }
        )

        async with session_factory() as session:
            calc = TaskLoadCalculator(
                repository=UserTaskLoadRepository(session),
                summary_repository=AnalyticsSummaryRepository(session),
            )
            load = await calc.calculate_user_project_load(user_id)
            assert load.active_projects_count == 1
            assert load.accessible_boards_count == 3
            assert load.boards_by_project == {project_2: 3}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        async with session_factory() as cleanup:
            await cleanup.execute(
                delete(AnalyticsSummaryModel).where(
                    (
                        (AnalyticsSummaryModel.scope_type == "user")
                        & (AnalyticsSummaryModel.scope_id == user_id)
                    )
                    | (
                        (AnalyticsSummaryModel.period_start == event_date)
                        & (AnalyticsSummaryModel.period_end == event_date)
                    )
                )
            )
            await cleanup.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_integration_event_processor_task_load_idempotency_in_mysql() -> None:
    user_a = 982_001
    user_b = 982_002
    creator_id = 982_003
    project_id = 982_101
    event_date = dt.date(2031, 9, 10)
    event_ids = [
        "evt-idemp-create-1",
        "evt-idemp-reassign-1",
        "evt-idemp-complete-1",
        "evt-idemp-delete-1",
        "evt-idemp-restore-1",
    ]

    engine = create_async_engine(MYSQL_DSN, pool_pre_ping=True)
    session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    async def _snapshot(uid: int, pid: int | None) -> tuple[int, int, int]:
        async with session_factory() as session:
            stmt = select(UserTaskLoadModel).where(
                UserTaskLoadModel.user_id == uid,
                UserTaskLoadModel.date == event_date,
                UserTaskLoadModel.project_id.is_(None)
                if pid is None
                else UserTaskLoadModel.project_id == pid,
            )
            result = await session.execute(stmt)
            matching = list(result.scalars().all())
            assert len(matching) == 1
            row = matching[0]
            return (row.total_tasks, row.active_tasks, row.completed_tasks)

    try:
        import httpx

        from app.infrastructure.php_client import PHPClient

        async def _empty_php(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"items": []})

        php_stub = PHPClient(base_url="http://webserver", transport=httpx.MockTransport(_empty_php))
        await php_stub.connect()
        processor = build_default_event_processor(engine, php_client=php_stub)

        create_event = {
            "event_id": event_ids[0],
            "event_type": "TaskCreated",
            "entity_type": "Task",
            "entity_id": 7701,
            "user_id": creator_id,
            "project_id": project_id,
            "board_id": 1,
            "payload": {"column_id": 10, "assignedTo": user_a},
            "occurred_at": "2031-09-10T09:00:00Z",
        }
        await processor.process_event(create_event)
        await processor.process_event(create_event)
        assert await _snapshot(user_a, project_id) == (1, 1, 0)
        assert await _snapshot(user_a, None) == (1, 1, 0)
        async with session_factory() as session:
            creator_load = await session.scalar(
                select(UserTaskLoadModel.id).where(UserTaskLoadModel.user_id == creator_id),
            )
        assert creator_load is None

        reassign_event = {
            "event_id": event_ids[1],
            "event_type": "TaskAssigned",
            "entity_type": "Task",
            "entity_id": 7701,
            "user_id": creator_id,
            "project_id": project_id,
            "board_id": 1,
            "payload": {"assignedTo": user_b},
            "occurred_at": "2031-09-10T10:00:00Z",
        }
        await processor.process_event(reassign_event)
        a_proj_after_reassign = await _snapshot(user_a, project_id)
        a_all_after_reassign = await _snapshot(user_a, None)
        b_proj_after_reassign = await _snapshot(user_b, project_id)
        b_all_after_reassign = await _snapshot(user_b, None)
        assert b_proj_after_reassign == (1, 1, 0)
        assert b_all_after_reassign == (1, 1, 0)

        await processor.process_event(reassign_event)
        assert await _snapshot(user_a, project_id) == a_proj_after_reassign
        assert await _snapshot(user_a, None) == a_all_after_reassign
        assert await _snapshot(user_b, project_id) == b_proj_after_reassign
        assert await _snapshot(user_b, None) == b_all_after_reassign

        complete_event = {
            "event_id": event_ids[2],
            "event_type": "TaskMovedToColumn",
            "entity_type": "Task",
            "entity_id": 7701,
            "task_id": 7701,
            "assignee_id": user_b,
            "project_id": project_id,
            "board_id": 1,
            "payload": {"oldColumnId": 10, "newColumnId": 99},
            "was_final": False,
            "is_final": True,
            "occurred_at": "2031-09-10T11:00:00Z",
        }
        await processor.process_event(complete_event)
        assert await _snapshot(user_b, project_id) == (1, 0, 1)
        assert await _snapshot(user_b, None) == (1, 0, 1)
        await processor.process_event(complete_event)
        assert await _snapshot(user_b, project_id) == (1, 0, 1)
        assert await _snapshot(user_b, None) == (1, 0, 1)

        delete_event = {
            "event_id": event_ids[3],
            "event_type": "TaskSoftDeleted",
            "task_id": 7701,
            "assignee_id": user_b,
            "project_id": project_id,
            "is_completed": True,
            "occurred_at": "2031-09-10T12:00:00Z",
        }
        await processor.process_event(delete_event)
        b_proj_after_delete = await _snapshot(user_b, project_id)
        b_all_after_delete = await _snapshot(user_b, None)
        await processor.process_event(delete_event)
        assert await _snapshot(user_b, project_id) == b_proj_after_delete
        assert await _snapshot(user_b, None) == b_all_after_delete

        restore_event = {
            "event_id": event_ids[4],
            "event_type": "TaskRestored",
            "task_id": 7701,
            "assignee_id": user_b,
            "project_id": project_id,
            "occurred_at": "2031-09-10T13:00:00Z",
        }
        await processor.process_event(restore_event)
        b_proj_after_restore = await _snapshot(user_b, project_id)
        b_all_after_restore = await _snapshot(user_b, None)
        await processor.process_event(restore_event)
        assert await _snapshot(user_b, project_id) == b_proj_after_restore
        assert await _snapshot(user_b, None) == b_all_after_restore
    finally:
        dedup_keys = [_dedup_key_and_bucket(eid)[0] for eid in event_ids]
        async with session_factory() as cleanup:
            await cleanup.execute(
                delete(UserTaskLoadModel).where(UserTaskLoadModel.user_id.in_([user_a, user_b]))
            )
            await cleanup.execute(
                delete(AnalyticsSummaryModel).where(
                    (
                        (AnalyticsSummaryModel.period_start == event_date)
                        & (AnalyticsSummaryModel.period_end == event_date)
                    )
                    | (
                        (AnalyticsSummaryModel.period_start == _DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.period_end == _DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.metric_key.in_(dedup_keys))
                    )
                )
            )
            await cleanup.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_integration_interruption_before_marker_and_message_id_dedup_in_mysql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_interrupted = 982_050
    user_stream = 982_051
    project_id = 982_150
    event_date = dt.date(2031, 9, 11)
    interrupted_event_id = "evt-idemp-interrupted-1"
    stream_message_id = "1700000000000-0"

    engine = create_async_engine(MYSQL_DSN, pool_pre_ping=True)
    session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    async def _snapshot(uid: int, pid: int | None) -> tuple[int, int, int]:
        async with session_factory() as session:
            stmt = select(UserTaskLoadModel).where(
                UserTaskLoadModel.user_id == uid,
                UserTaskLoadModel.date == event_date,
                UserTaskLoadModel.project_id.is_(None)
                if pid is None
                else UserTaskLoadModel.project_id == pid,
            )
            result = await session.execute(stmt)
            matching = list(result.scalars().all())
            assert len(matching) == 1
            row = matching[0]
            return (row.total_tasks, row.active_tasks, row.completed_tasks)

    try:
        interrupted_payload = {
            "event_id": interrupted_event_id,
            "event_type": "TaskCreated",
            "entity_type": "Task",
            "entity_id": 7801,
            "task_id": 7801,
            "board_id": 1,
            "payload": {"column_id": 10},
            "user_id": user_interrupted,
            "assignee_id": user_interrupted,
            "project_id": project_id,
            "occurred_at": "2031-09-11T09:00:00Z",
        }

        original_mark = TaskLoadCalculator._mark_event_processed
        fail_once = {"triggered": False}

        async def _fail_before_marker(
            self: TaskLoadCalculator,
            event_id: str,
            occurred_at: dt.datetime,
        ) -> None:
            if event_id == interrupted_event_id and not fail_once["triggered"]:
                fail_once["triggered"] = True
                raise RuntimeError("Simulated interruption before saving dedup marker")
            await original_mark(self, event_id, occurred_at)

        monkeypatch.setattr(TaskLoadCalculator, "_mark_event_processed", _fail_before_marker)

        processor = build_default_event_processor(engine)
        with pytest.raises(RuntimeError, match="Simulated interruption before saving dedup marker"):
            await processor.process_event(interrupted_payload)

        async with session_factory() as session:
            stmt = select(UserTaskLoadModel).where(
                UserTaskLoadModel.user_id == user_interrupted,
                UserTaskLoadModel.date == event_date,
            )
            result = await session.execute(stmt)
            assert list(result.scalars().all()) == []

        await processor.process_event(interrupted_payload)
        await processor.process_event(interrupted_payload)
        assert await _snapshot(user_interrupted, project_id) == (1, 1, 0)
        assert await _snapshot(user_interrupted, None) == (1, 1, 0)

        payload_without_event_id = {
            "event_type": "TaskCreated",
            "entity_type": "Task",
            "entity_id": 7802,
            "task_id": 7802,
            "board_id": 1,
            "payload": {"column_id": 10},
            "user_id": user_stream,
            "assignee_id": user_stream,
            "project_id": project_id,
            "occurred_at": "2031-09-11T10:00:00Z",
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
        assert await _snapshot(user_stream, project_id) == (1, 1, 0)
        assert await _snapshot(user_stream, None) == (1, 1, 0)
    finally:
        dedup_keys = [
            _dedup_key_and_bucket(interrupted_event_id)[0],
            _dedup_key_and_bucket(stream_message_id)[0],
        ]
        async with session_factory() as cleanup:
            await cleanup.execute(
                delete(UserTaskLoadModel).where(
                    UserTaskLoadModel.user_id.in_([user_interrupted, user_stream])
                )
            )
            await cleanup.execute(
                delete(AnalyticsSummaryModel).where(
                    (
                        (AnalyticsSummaryModel.period_start == event_date)
                        & (AnalyticsSummaryModel.period_end == event_date)
                    )
                    | (
                        (AnalyticsSummaryModel.period_start == _DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.period_end == _DEDUP_MARKER_DATE)
                        & (AnalyticsSummaryModel.metric_key.in_(dedup_keys))
                    )
                )
            )
            await cleanup.commit()
        await engine.dispose()
