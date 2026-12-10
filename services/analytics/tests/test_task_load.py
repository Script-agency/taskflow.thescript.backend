from __future__ import annotations

import datetime as dt
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.calculators.task_load import (
    TaskLoadCalculator,
)
from app.config import settings
from app.infrastructure.db import AnalyticsSummaryModel, UserTaskLoadModel
from app.infrastructure.repositories import (
    AnalyticsSummaryRepository,
    UserLoadAverage,
    UserTaskLoadRepository,
)
from app.orchestration.event_processor import build_default_event_processor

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

    # task_created обновляет проектный и общий (project_id=None) срезы
    await calc.handle_event(
        {
            "event_type": "TaskCreatedEvent",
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

    # Перемещение между нефинальными колонками ничего не меняет
    repo.upsert_daily_load.reset_mock()
    await calc.handle_event(
        {
            "event_type": "task_moved",
            "assignee_id": 10,
            "project_id": 5,
            "old_column_id": 1,
            "new_column_id": 2,
            "occurred_at": "2031-08-01T11:00:00",
        }
    )
    repo.upsert_daily_load.assert_not_awaited()

    # Перемещение в финальную колонку (через final_column_ids) переводит задачу в completed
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
            "event_type": "TaskMovedToColumnEvent",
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

    # Смена исполнителя на того же самого — no-op
    repo.upsert_daily_load.reset_mock()
    await calc.handle_task_assigned(old_user_id=10, new_user_id=10, project_id=5)
    repo.upsert_daily_load.assert_not_awaited()

    # Ошибки валидации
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
    # 2031-08-04 (пн), 2031-08-06 (ср) — неделя 32; 2031-08-11 (пн) — неделя 33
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
    # Чистые расчётные методы
    project_dto = TaskLoadCalculator.compute_project_load(
        user_id=42,
        projects=[
            {"id": 1, "is_active": True, "boards": [{"id": 10}, {"id": 11, "deleted_at": "2026"}]},
            {"id": 2, "is_active": True, "boards_count": 3},
            {"id": 3, "is_archived": True, "boards_count": 5},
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
            {"company_id": 200, "role": {"name": "Project Manager"}},
            {"company_id": 300, "role": "owner"},
            {"company_id": 400, "role": "member", "deleted_at": "2026-01-01"},
        ],
    )
    assert company_dto.companies_count == 3
    assert company_dto.role_distribution == {"owner": 2, "project_manager": 1}

    # Агрегация через PHPClient
    php_client = AsyncMock()
    php_client.get_project.side_effect = [
        {"id": 10, "is_active": True},
        {"id": 20, "status": "archived"},
    ]
    php_client.get_project_members.return_value = [{"user_id": 42, "is_active": True}]
    php_client.get_project_boards.return_value = [
        {"id": 101},
        {"id": 102},
        {"id": 103, "is_deleted": True},
    ]
    php_client.get_company_members.side_effect = [
        [{"user_id": 42, "role_id": 7}],
        [{"user_id": 99, "role": "admin"}],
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

            # День 1 (2031-08-04, пн): user_a получает 2 задачи в project_1 и 1 в project_2
            await calc.handle_event(
                {
                    "event_type": "task_created",
                    "assignee_id": user_a,
                    "project_id": project_1,
                    "occurred_at": "2031-08-04T09:00:00",
                }
            )
            await calc.handle_event(
                {
                    "event_type": "task_assigned",
                    "assignee_id": user_a,
                    "project_id": project_1,
                    "occurred_at": "2031-08-04T10:00:00",
                }
            )
            await calc.handle_event(
                {
                    "event_type": "task_created",
                    "assignee_id": user_a,
                    "project_id": project_2,
                    "occurred_at": "2031-08-04T11:00:00",
                }
            )
            await session.commit()

            # День 2 (2031-08-05, вт): перенос в финальную колонку + смена исполнителя
            await calc.handle_event(
                {
                    "event_type": "task_moved",
                    "assignee_id": user_a,
                    "project_id": project_1,
                    "old_column_id": 10,
                    "new_column_id": 50,
                    "occurred_at": "2031-08-05T10:00:00",
                }
            )
            await calc.handle_event(
                {
                    "event_type": "task_reassigned",
                    "old_assignee_id": user_a,
                    "new_assignee_id": user_b,
                    "project_id": project_1,
                    "occurred_at": "2031-08-05T12:00:00",
                }
            )
            await session.commit()

            # День 3 (2031-08-11, след. неделя): мягкое удаление и восстановление задачи у user_b
            await calc.handle_event(
                {
                    "event_type": "task_deleted",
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
                    "event_type": "task_restored",
                    "assignee_id": user_b,
                    "project_id": project_1,
                    "occurred_at": "2031-08-11T15:00:00",
                }
            )
            await session.commit()

            # Проверяем проектный срез user_a по дням:
            # 08-04: (2, 2, 0); 08-05: 1 завершена + 1 передана user_b -> (1, 0, 1)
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

            # Проверяем общий срез user_a (project_id=None):
            # 08-04: (3, 3, 0); 08-05: (2, 1, 1)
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

            # Проверяем динамику по неделям и среднее у user_b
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

            # Добавляем участника в 2 проекта + проверяем идемпотентность повтора
            await calc.handle_event(
                {
                    "event_type": "project_member_added",
                    "user_id": user_id,
                    "project_id": 101,
                    "boards_count": 3,
                    "occurred_at": "2031-08-04T10:00:00",
                }
            )
            await calc.handle_event(
                {
                    "event_type": "project_member_added",
                    "user_id": user_id,
                    "project_id": 101,
                    "boards_count": 3,
                    "occurred_at": "2031-08-04T10:01:00",
                }
            )
            await calc.handle_event(
                {
                    "event_type": "project_member_added",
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

            # Удаляем из проекта 101 (без boards_count в событии)
            await calc.handle_event(
                {
                    "event_type": "project_member_removed",
                    "user_id": user_id,
                    "project_id": 101,
                    "occurred_at": "2031-08-04T11:00:00",
                }
            )
            proj_load_after = await calc.calculate_user_project_load(user_id)
            assert proj_load_after.active_projects_count == 1
            assert proj_load_after.accessible_boards_count == 2
            assert proj_load_after.project_ids == (102,)

            # Добавляем участника в 3 компании, проверяем повтор, смену роли и удаление
            await calc.handle_event(
                {
                    "event_type": "company_member_added",
                    "user_id": user_id,
                    "company_id": 201,
                    "role": "Admin",
                    "occurred_at": "2031-08-04T12:00:00",
                }
            )
            await calc.handle_event(
                {
                    "event_type": "company_member_added",
                    "user_id": user_id,
                    "company_id": 201,
                    "role": "Admin",
                    "occurred_at": "2031-08-04T12:01:00",
                }
            )
            await calc.handle_event(
                {
                    "event_type": "company_member_added",
                    "user_id": user_id,
                    "company_id": 202,
                    "role": "Member",
                    "occurred_at": "2031-08-04T12:02:00",
                }
            )
            await calc.handle_event(
                {
                    "event_type": "company_member_added",
                    "user_id": user_id,
                    "company_id": 203,
                    "role": "Admin",
                    "occurred_at": "2031-08-04T12:03:00",
                }
            )

            comp = await calc.calculate_user_company_membership(user_id)
            assert comp.companies_count == 3
            assert comp.role_distribution == {"admin": 2, "member": 1}

            # Меняем роль в компании 202 с member на owner
            await calc.handle_event(
                {
                    "event_type": "company_member_role_updated",
                    "user_id": user_id,
                    "company_id": 202,
                    "role": "Owner",
                    "occurred_at": "2031-08-04T13:00:00",
                }
            )
            comp_reassigned = await calc.calculate_user_company_membership(user_id)
            assert comp_reassigned.companies_count == 3
            assert comp_reassigned.role_distribution == {"admin": 2, "owner": 1}

            # Удаляем из компании 201
            await calc.handle_event(
                {
                    "event_type": "company_member_removed",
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
            {"id": 1, "name": "Dev", "is_active": True},
            {"id": 2, "name": "QA", "is_active": True},
            {"id": 3, "name": "Archived", "is_archived": True},
            {"id": 4, "name": "Deleted", "deleted_at": "2031-08-01T00:00:00Z"},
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
                self.send_response(404)
                self.end_headers()
                return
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

        # Event without boards_count or board_ids: boards must be fetched via PHPClient
        executed = await processor.process_event(
            {
                "event_type": "project_member_added",
                "user_id": user_id,
                "project_id": project_1,
                "occurred_at": "2031-08-15T10:00:00Z",
            }
        )
        assert executed == ["task_load", "summary"]
        assert requested_paths == [f"/project/{project_1}/board"]

        async with session_factory() as session:
            calc = TaskLoadCalculator(
                repository=UserTaskLoadRepository(session),
                summary_repository=AnalyticsSummaryRepository(session),
            )
            load = await calc.calculate_user_project_load(user_id)
            assert load.active_projects_count == 1
            assert load.accessible_boards_count == 2
            assert load.boards_by_project == {project_1: 2}

        # Second project without boards_count adds 3 active boards -> total 5
        await processor.process_event(
            {
                "event_type": "project_member_added",
                "user_id": user_id,
                "project_id": project_2,
                "occurred_at": "2031-08-15T11:00:00Z",
            }
        )
        assert requested_paths == [
            f"/project/{project_1}/board",
            f"/project/{project_2}/board",
        ]

        async with session_factory() as session:
            calc = TaskLoadCalculator(
                repository=UserTaskLoadRepository(session),
                summary_repository=AnalyticsSummaryRepository(session),
            )
            load = await calc.calculate_user_project_load(user_id)
            assert load.active_projects_count == 2
            assert load.accessible_boards_count == 5
            assert load.boards_by_project == {project_1: 2, project_2: 3}

        # Removing first project leaves only second project's 3 boards
        await processor.process_event(
            {
                "event_type": "project_member_removed",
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
