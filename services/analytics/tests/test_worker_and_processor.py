import asyncio
import datetime as dt
import logging
import os
import signal
import uuid
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.infrastructure.db import (
    AnalyticsSummaryModel,
    KtuRecordModel,
    TaskDwellTimeModel,
    UserTaskLoadModel,
)
from app.infrastructure.redis_client import RedisClient, StreamEvent
from app.infrastructure.repositories import (
    AnalyticsSummaryRepository,
    KtuRepository,
    TaskDwellTimeRepository,
    UserTaskLoadRepository,
)
from app.orchestration.event_processor import (
    EVENT_CALCULATOR_ROUTES,
    EventProcessor,
    HandlerNotRegisteredError,
    UnroutableEventError,
    build_default_event_processor,
)
from app.worker import AnalyticsWorker

REDIS_URL = os.getenv("REDIS_URL", "redis://cache:6379/0")
MYSQL_DSN = os.getenv("MYSQL_DSN", settings.mysql_dsn)


@pytest.mark.asyncio
async def test_event_processor_routing_and_strict_unhandled_checks():
    processor = EventProcessor()
    calls: list[tuple[str, int]] = []

    def stub(name: str):
        async def _run(payload: dict) -> None:
            calls.append((name, int(payload["task_id"])))

        return _run

    processor.register_calculator("dwell_time", stub("dwell_time"))
    processor.register_calculator("task_load", stub("task_load"))
    processor.register_calculator("summary", stub("summary"))

    executed = await processor.process_event({"event_type": "TaskCreated", "task_id": 7})
    assert executed == ["dwell_time", "task_load", "summary"]
    assert calls == [("dwell_time", 7), ("task_load", 7), ("summary", 7)]

    # ktu is not registered -> must raise so worker will NOT ack
    with pytest.raises(HandlerNotRegisteredError):
        await processor.process_event({"event_type": "StickerAttachedToTask", "task_id": 7})

    # Unknown event type -> must raise so worker will NOT ack
    with pytest.raises(UnroutableEventError):
        await processor.process_event({"event_type": "unknown_event", "task_id": 7})


@pytest.mark.asyncio
async def test_worker_reclaim_retry_and_ack_only_after_success(caplog):
    caplog.set_level(logging.WARNING)
    redis_mock = AsyncMock()
    processor = EventProcessor()
    executed: list[tuple[str, int]] = []
    attempts: dict[int, int] = {}

    def make_handler(calc_name: str):
        async def _handler(payload: dict) -> None:
            task_id = int(payload["task_id"])
            if calc_name == "task_load" and payload.get("flaky"):
                attempts[task_id] = attempts.get(task_id, 0) + 1
                if attempts[task_id] == 1:
                    raise ValueError("Transient handler failure")
            executed.append((calc_name, task_id))

        return _handler

    processor.register_calculator("task_load", make_handler("task_load"))
    processor.register_calculator("summary", make_handler("summary"))

    worker = AnalyticsWorker(
        redis_client=redis_mock,
        event_processor=processor,
        base_backoff=0.01,
        max_backoff=0.02,
    )

    stale_event = StreamEvent(
        message_id="1-0",
        payload={"event_type": "TaskUpdated", "task_id": 10},
    )
    bad_json_event = StreamEvent(
        message_id="2-0",
        payload={"__invalid_json__": True, "raw": "{broken"},
    )
    flaky_event = StreamEvent(
        message_id="3-0",
        payload={"event_type": "TaskUpdated", "task_id": 20, "flaky": True},
    )
    unhandled_event = StreamEvent(
        message_id="4-0",
        payload={"event_type": "StickerAttachedToTask", "task_id": 30},
    )

    redis_mock.reclaim_stale_events.side_effect = [[stale_event], [flaky_event], []]
    redis_mock.read_events.side_effect = [[bad_json_event, flaky_event], [unhandled_event]]

    sleep_calls = 0

    async def stop_after_second_error(_seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls >= 2:
            worker.request_shutdown()

    worker._sleep_or_stop = stop_after_second_error  # type: ignore[method-assign]

    await worker.run()

    assert executed == [
        ("task_load", 10),
        ("summary", 10),
        ("task_load", 20),
        ("summary", 20),
    ]
    acked = [call.args[0] for call in redis_mock.ack_event.call_args_list]
    assert acked == ["1-0", "2-0", "3-0"]
    assert "4-0" not in acked
    assert "Invalid JSON in stream message 2-0" in caplog.text


@pytest.mark.asyncio
async def test_worker_does_not_ack_when_processor_executes_nothing():
    redis_mock = AsyncMock()
    processor_mock = AsyncMock()
    processor_mock.process_event.return_value = []

    worker = AnalyticsWorker(
        redis_client=redis_mock,
        event_processor=processor_mock,
        base_backoff=0.01,
        max_backoff=0.02,
    )
    event = StreamEvent(message_id="9-0", payload={"event_type": "TaskCreated", "task_id": 1})
    redis_mock.reclaim_stale_events.return_value = []
    redis_mock.read_events.return_value = [event]

    async def stop_on_sleep(_seconds: float) -> None:
        worker.request_shutdown()

    worker._sleep_or_stop = stop_on_sleep  # type: ignore[method-assign]

    await worker.run()

    redis_mock.ack_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_worker_graceful_shutdown_on_sigterm():
    redis_mock = AsyncMock()
    processor = EventProcessor()
    started = asyncio.Event()
    finished = asyncio.Event()

    async def slow_handler(_payload: dict) -> None:
        started.set()
        await asyncio.sleep(0.05)
        finished.set()

    processor.register_calculator("task_load", slow_handler)
    processor.register_calculator("summary", AsyncMock())

    worker = AnalyticsWorker(
        redis_client=redis_mock,
        event_processor=processor,
        block_ms=50,
    )
    event = StreamEvent(message_id="10-0", payload={"event_type": "TaskUpdated", "task_id": 55})
    redis_mock.reclaim_stale_events.return_value = []
    redis_mock.read_events.side_effect = [[event], []]

    task = asyncio.create_task(worker.run())
    await asyncio.wait_for(started.wait(), timeout=2.0)

    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(task, timeout=2.0)

    assert finished.is_set()
    redis_mock.ack_event.assert_awaited_once_with("10-0")
    redis_mock.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_worker_end_to_end_with_real_redis_stubs_and_sigterm(caplog):
    caplog.set_level(logging.WARNING)
    stream = f"test:worker:{uuid.uuid4().hex}"
    group = "test-worker-group"

    seed_client = RedisClient(REDIS_URL, stream_name=stream, consumer_group=group)
    worker_client = RedisClient(REDIS_URL, stream_name=stream, consumer_group=group)

    processed: list[int] = []
    fail_once_done = False
    all_done = asyncio.Event()

    async def stub_load(payload: dict) -> None:
        nonlocal fail_once_done
        task_id = int(payload["task_id"])
        if task_id == 202 and not fail_once_done:
            fail_once_done = True
            raise RuntimeError("Simulated transient failure")
        processed.append(task_id)
        if set(processed) >= {101, 202}:
            all_done.set()

    async def stub_summary(_payload: dict) -> None:
        return None

    processor = EventProcessor()
    processor.register_calculator("task_load", stub_load)
    processor.register_calculator("summary", stub_summary)

    await seed_client.connect()
    try:
        await seed_client.ensure_consumer_group()

        await seed_client.publish_event({"event_type": "TaskUpdated", "task_id": 101})
        stale = await seed_client.read_events(consumer_name="crashed-worker", count=1, block_ms=200)
        assert len(stale) == 1

        await seed_client._get_client().xadd(stream, {"data": "{not-valid-json"})
        await seed_client.publish_event({"event_type": "TaskUpdated", "task_id": 202})

        await asyncio.sleep(0.05)

        worker = AnalyticsWorker(
            redis_client=worker_client,
            event_processor=processor,
            consumer_name="live-worker",
            batch_size=5,
            block_ms=50,
            reclaim_idle_ms=10,
            base_backoff=0.03,
            max_backoff=0.05,
        )

        worker_task = asyncio.create_task(worker.run())
        await asyncio.wait_for(all_done.wait(), timeout=5.0)
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(worker_task, timeout=3.0)

        assert sorted(processed) == [101, 202]
        assert "Invalid JSON in stream message" in caplog.text

        pending_info = await seed_client._get_client().xpending(stream, group)
        assert pending_info["pending"] == 0
    finally:
        await seed_client._get_client().delete(stream)
        await seed_client.close()


def test_default_processor_registers_all_routed_handlers():
    dummy_engine = AsyncMock()
    processor = build_default_event_processor(dummy_engine)
    expected = {"dwell_time", "task_load", "ktu", "summary"}
    assert set(processor.registered_calculators) == expected
    for route_calculators in EVENT_CALCULATOR_ROUTES.values():
        assert set(route_calculators).issubset(expected)


@pytest.mark.asyncio
async def test_real_worker_processes_events_with_repositories_and_acks_in_redis():
    stream = f"test:worker:real:{uuid.uuid4().hex}"
    group = "test-real-worker-group"

    test_project_id = 980_001
    test_board_id = 980_002
    test_task_id = 980_003
    test_user_id = 980_004
    test_col_from = 980_010
    test_col_to = 980_011
    event_day = dt.date(2031, 6, 15)
    t_created = dt.datetime(2031, 6, 15, 10, 0, 0)
    t_moved = dt.datetime(2031, 6, 15, 10, 5, 0)
    t_completed = dt.datetime(2031, 6, 15, 10, 15, 0)

    engine = create_async_engine(MYSQL_DSN, pool_pre_ping=True)
    session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    seed_client = RedisClient(REDIS_URL, stream_name=stream, consumer_group=group)
    worker_client = RedisClient(REDIS_URL, stream_name=stream, consumer_group=group)
    import httpx

    from app.infrastructure.php_client import PHPClient

    async def php_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/board/{test_board_id}/column":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": test_col_from, "name": "In Progress", "isFinal": False},
                        {"id": test_col_to, "name": "Done", "isFinal": True},
                    ],
                },
            )
        if request.url.path == f"/project/{test_project_id}/board":
            return httpx.Response(
                200,
                json={"items": [{"id": test_board_id, "projectId": test_project_id}]},
            )
        if request.url.path == f"/project/{test_project_id}/member":
            return httpx.Response(
                200,
                json={"items": [{"userId": test_user_id, "role": "developer"}]},
            )
        if request.url.path == "/task-priority":
            return httpx.Response(200, json={"items": []})
        if request.url.path == "/task" and request.url.params.get("boardId") == str(test_board_id):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": test_task_id,
                            "boardId": test_board_id,
                            "columnId": test_col_to,
                            "assignedTo": test_user_id,
                            "createdAt": t_created.isoformat(),
                            "updatedAt": t_completed.isoformat(),
                        }
                    ],
                },
            )
        if request.url.path == f"/task/{test_task_id}/sticker":
            return httpx.Response(
                200,
                json={"items": [{"id": 1, "name": "SP", "data": {"value": 5}}]},
            )
        return httpx.Response(404, json={"error": "Not found"})

    php_client = PHPClient(
        base_url="http://webserver",
        transport=httpx.MockTransport(php_handler),
    )
    await php_client.connect()
    processor = build_default_event_processor(engine, php_client=php_client)

    worker: AnalyticsWorker | None = None
    worker_task: asyncio.Task[None] | None = None

    await seed_client.connect()
    try:
        await seed_client.ensure_consumer_group()

        await seed_client.publish_event(
            {
                "event_type": "TaskCreated",
                "entity_type": "Task",
                "entity_id": test_task_id,
                "project_id": test_project_id,
                "board_id": test_board_id,
                "user_id": test_user_id,
                "payload": {"column_id": test_col_from, "assignedTo": test_user_id},
                "occurred_at": t_moved.isoformat(),
            }
        )
        await seed_client.publish_event(
            {
                "event_type": "TaskMovedToColumn",
                "entity_type": "Task",
                "entity_id": test_task_id,
                "project_id": test_project_id,
                "board_id": test_board_id,
                "user_id": test_user_id,
                "payload": {"oldColumnId": test_col_from, "newColumnId": test_col_to},
                "occurred_at": t_completed.isoformat(),
            }
        )
        await seed_client.publish_event(
            {
                "event_type": "StickerAttachedToTask",
                "entity_type": "Task",
                "entity_id": test_task_id,
                "project_id": test_project_id,
                "board_id": test_board_id,
                "user_id": test_user_id,
                "payload": {"stickerId": 1},
                "occurred_at": t_completed.isoformat(),
            }
        )

        worker = AnalyticsWorker(
            redis_client=worker_client,
            event_processor=processor,
            consumer_name="real-e2e-worker",
            batch_size=10,
            block_ms=50,
            reclaim_idle_ms=60_000,
            base_backoff=0.05,
            max_backoff=0.1,
        )
        worker_task = asyncio.create_task(worker.run())

        deadline = asyncio.get_running_loop().time() + 10.0
        while asyncio.get_running_loop().time() < deadline:
            groups = await seed_client._get_client().xinfo_groups(stream)
            group_info = next((g for g in groups if g["name"] == group), None)
            entries_read = group_info.get("entries-read") if group_info is not None else None
            if (
                group_info is not None
                and isinstance(entries_read, int)
                and entries_read >= 3
                and group_info["pending"] == 0
            ):
                break
            await asyncio.sleep(0.05)

        worker.request_shutdown()
        await asyncio.wait_for(worker_task, timeout=5.0)
        worker_task = None

        pending_info = await seed_client._get_client().xpending(stream, group)
        assert pending_info["pending"] == 0

        async with session_factory() as session:
            load_repo = UserTaskLoadRepository(session)
            summary_repo = AnalyticsSummaryRepository(session)
            ktu_repo = KtuRepository(session)
            dwell_repo = TaskDwellTimeRepository(session)

            loads = await load_repo.get_dynamics(
                user_id=test_user_id,
                project_id=test_project_id,
                period_start=event_day,
                period_end=event_day,
            )
            assert len(loads) == 1
            assert loads[0].total_tasks == 1
            assert loads[0].active_tasks == 0
            assert loads[0].completed_tasks == 1

            summaries = await summary_repo.get_summary(
                scope_type="project",
                scope_id=test_project_id,
                period_start=event_day,
                period_end=event_day,
            )
            summary_map = {row.metric_key: row.metric_value for row in summaries}
            assert summary_map["total_actions"] == Decimal("3.0000")
            assert summary_map["actions.TaskCreated"] == Decimal("1.0000")
            assert summary_map["total_tasks"] == Decimal("1.0000")
            assert summary_map["completed_tasks"] == Decimal("1.0000")

            ktu_rows = await ktu_repo.get_by_project(
                project_id=test_project_id,
                period_start=dt.date(2031, 6, 1),
                period_end=dt.date(2031, 6, 30),
            )
            assert len(ktu_rows) == 1
            assert ktu_rows[0].user_id == test_user_id
            assert ktu_rows[0].user_sp_sum == Decimal("5.00")
            assert ktu_rows[0].ktu_value == Decimal("100.00")

            dwell_stats = await dwell_repo.get_average_by_column(project_id=test_project_id)
            dwell_by_col = {item.column_id: item.avg_dwell_seconds for item in dwell_stats}
            assert dwell_by_col[test_col_from] == pytest.approx(600.0)
    finally:
        if worker_task is not None and not worker_task.done():
            if worker is not None:
                worker.request_shutdown()
            await asyncio.wait_for(worker_task, timeout=5.0)
        async with session_factory() as cleanup_session:
            await cleanup_session.execute(
                delete(TaskDwellTimeModel).where(TaskDwellTimeModel.project_id == test_project_id)
            )
            await cleanup_session.execute(
                delete(UserTaskLoadModel).where(UserTaskLoadModel.user_id == test_user_id)
            )
            await cleanup_session.execute(
                delete(KtuRecordModel).where(KtuRecordModel.project_id == test_project_id)
            )
            await cleanup_session.execute(
                delete(AnalyticsSummaryModel).where(
                    AnalyticsSummaryModel.period_start == event_day,
                    AnalyticsSummaryModel.period_end == event_day,
                )
            )
            await cleanup_session.commit()
        await seed_client._get_client().delete(stream)
        await seed_client.close()
        await php_client.close()
        await engine.dispose()


def test_event_processor_routes_cover_all_php_events() -> None:
    expected_php_events = {
        "TaskCreated",
        "TaskMovedToColumn",
        "TaskAssigned",
        "TaskUpdated",
        "TaskSoftDeleted",
        "TaskRestored",
        "CommentAdded",
        "CommentUpdated",
        "StickerAttachedToTask",
        "TimerStarted",
        "TimerStopped",
        "IntervalLogged",
        "ProjectCreated",
        "ProjectMemberAdded",
        "ProjectMemberRemoved",
        "BoardCreated",
        "InvitationAccepted",
        "CompanyCreated",
        "CompanyMemberAdded",
        "CompanyMemberRemoved",
        "CompanyInvitationAccepted",
    }
    assert expected_php_events.issubset(EVENT_CALCULATOR_ROUTES.keys())
    assert EVENT_CALCULATOR_ROUTES["TaskCreated"] == ("dwell_time", "task_load", "summary")
    assert EVENT_CALCULATOR_ROUTES["TaskUpdated"] == ("task_load", "summary")
    assert EVENT_CALCULATOR_ROUTES["CommentAdded"] == ("summary",)
    assert EVENT_CALCULATOR_ROUTES["ProjectCreated"] == ("task_load", "summary")
    assert EVENT_CALCULATOR_ROUTES["BoardCreated"] == ("task_load", "summary")
    assert EVENT_CALCULATOR_ROUTES["CompanyCreated"] == ("task_load", "summary")
    assert EVENT_CALCULATOR_ROUTES["InvitationAccepted"] == ("task_load", "ktu", "summary")
    assert EVENT_CALCULATOR_ROUTES["ProjectMemberAdded"] == ("task_load", "ktu", "summary")
    assert EVENT_CALCULATOR_ROUTES["ProjectMemberRemoved"] == ("task_load", "ktu", "summary")
    for ktu_event in (
        "TaskMovedToColumn",
        "StickerAttachedToTask",
        "TaskAssigned",
        "TaskSoftDeleted",
        "TaskRestored",
        "ProjectMemberAdded",
        "ProjectMemberRemoved",
        "InvitationAccepted",
    ):
        assert "ktu" in EVENT_CALCULATOR_ROUTES[ktu_event]


@pytest.mark.asyncio
async def test_php_events_sync_dwell_task_load_summary_and_ktu() -> None:
    """Verify EventProcessor syncs PHP events across dwell_time, task_load, summary, and ktu."""
    import httpx

    from app.infrastructure.php_client import PHPClient

    engine = create_async_engine(MYSQL_DSN, pool_pre_ping=True)
    session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    test_project_id = 989_201
    test_board_id = 989_202
    test_task_id = 989_203
    test_creator_id = 989_204
    test_assignee_id = 989_205
    test_col_todo = 989_210
    test_col_done = 989_211
    event_day = dt.date(2031, 8, 15)

    async def php_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/board/{test_board_id}/column":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": test_col_todo, "name": "To Do", "isFinal": False},
                        {"id": test_col_done, "name": "Done", "isFinal": True},
                    ],
                },
            )
        if request.url.path == f"/project/{test_project_id}/board":
            return httpx.Response(
                200,
                json={"items": [{"id": test_board_id, "projectId": test_project_id}]},
            )
        if request.url.path == f"/project/{test_project_id}/member":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"userId": test_creator_id, "role": "owner"},
                        {"userId": test_assignee_id, "role": "developer"},
                    ],
                },
            )
        if request.url.path == "/task-priority":
            return httpx.Response(200, json={"items": []})
        if request.url.path == "/task" and request.url.params.get("boardId") == str(test_board_id):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": test_task_id,
                            "boardId": test_board_id,
                            "columnId": test_col_done,
                            "assignedTo": test_assignee_id,
                            "createdAt": "2031-08-15T10:00:00Z",
                            "updatedAt": "2031-08-15T10:30:00Z",
                        },
                    ],
                },
            )
        if request.url.path == f"/task/{test_task_id}/sticker":
            return httpx.Response(
                200,
                json={"items": [{"id": 1, "name": "SP", "data": {"value": 5}}]},
            )
        return httpx.Response(404, json={"error": "Not found"})

    php_client = PHPClient(
        base_url="http://webserver",
        transport=httpx.MockTransport(php_handler),
    )
    await php_client.connect()
    processor = build_default_event_processor(engine, php_client=php_client)

    try:
        executed_create = await processor.process_event(
            {
                "event_id": "php-sync-1",
                "action_log_id": 7001,
                "event_type": "TaskCreated",
                "entity_type": "Task",
                "entity_id": test_task_id,
                "user_id": test_creator_id,
                "project_id": test_project_id,
                "board_id": test_board_id,
                "company_id": None,
                "payload": {"column_id": test_col_todo},
                "occurred_at": "2031-08-15 10:00:00",
            },
        )
        assert executed_create == ["dwell_time", "task_load", "summary"]

        await processor.process_event(
            {
                "event_id": "php-sync-2",
                "action_log_id": 7002,
                "event_type": "TaskAssigned",
                "entity_type": "Task",
                "entity_id": test_task_id,
                "user_id": test_creator_id,
                "project_id": test_project_id,
                "board_id": test_board_id,
                "company_id": None,
                "payload": {"assignedTo": test_assignee_id},
                "occurred_at": "2031-08-15 10:05:00",
            },
        )
        await processor.process_event(
            {
                "event_id": "php-sync-3",
                "action_log_id": 7003,
                "event_type": "TaskMovedToColumn",
                "entity_type": "Task",
                "entity_id": test_task_id,
                "user_id": test_assignee_id,
                "project_id": test_project_id,
                "board_id": test_board_id,
                "company_id": None,
                "payload": {"oldColumnId": test_col_todo, "newColumnId": test_col_done},
                "occurred_at": "2031-08-15 10:20:00",
            },
        )
        await processor.process_event(
            {
                "event_id": "php-sync-4",
                "action_log_id": 7004,
                "event_type": "StickerAttachedToTask",
                "entity_type": "Task",
                "entity_id": test_task_id,
                "user_id": test_assignee_id,
                "project_id": test_project_id,
                "board_id": test_board_id,
                "company_id": None,
                "payload": {"stickerId": 1},
                "occurred_at": "2031-08-15 10:25:00",
            },
        )
        await processor.process_event(
            {
                "event_id": "php-sync-5",
                "action_log_id": 7005,
                "event_type": "ProjectMemberAdded",
                "entity_type": "Project",
                "entity_id": test_project_id,
                "user_id": test_creator_id,
                "project_id": test_project_id,
                "board_id": None,
                "company_id": None,
                "payload": {"user_id": test_assignee_id, "role": "developer"},
                "occurred_at": "2031-08-15 10:30:00",
            },
        )

        async with session_factory() as session:
            dwell_stats = await TaskDwellTimeRepository(session).get_average_by_column(
                project_id=test_project_id,
            )
            by_col = {row.column_id: row.avg_dwell_seconds for row in dwell_stats}
            assert by_col[test_col_todo] == pytest.approx(1200.0)

            assignee_loads = await UserTaskLoadRepository(session).get_dynamics(
                user_id=test_assignee_id,
                project_id=test_project_id,
                period_start=event_day,
                period_end=event_day,
            )
            assert len(assignee_loads) == 1
            assert assignee_loads[0].total_tasks == 1
            assert assignee_loads[0].completed_tasks == 1
            assert assignee_loads[0].active_tasks == 0

            ktu_rows = await KtuRepository(session).get_by_project(
                project_id=test_project_id,
                period_start=dt.date(2031, 8, 1),
                period_end=dt.date(2031, 8, 31),
            )
            ktu_by_user = {row.user_id: row.ktu_value for row in ktu_rows}
            assert ktu_by_user[test_assignee_id] == Decimal("100.00")
            assert ktu_by_user[test_creator_id] == Decimal("0.00")

            user_summary_rows = await AnalyticsSummaryRepository(session).get_summary(
                scope_type="user",
                scope_id=test_assignee_id,
                period_start=None,
                period_end=None,
            )
            metrics = {r.metric_key: int(r.metric_value) for r in user_summary_rows}
            assert metrics["active_projects_count"] == 1
            assert metrics["accessible_boards_count"] == 1
    finally:
        async with session_factory() as cleanup_session:
            await cleanup_session.execute(
                delete(TaskDwellTimeModel).where(TaskDwellTimeModel.project_id == test_project_id),
            )
            await cleanup_session.execute(
                delete(UserTaskLoadModel).where(
                    UserTaskLoadModel.user_id.in_([test_creator_id, test_assignee_id]),
                ),
            )
            await cleanup_session.execute(
                delete(KtuRecordModel).where(KtuRecordModel.project_id == test_project_id),
            )
            await cleanup_session.execute(
                delete(AnalyticsSummaryModel).where(
                    AnalyticsSummaryModel.period_start == event_day,
                    AnalyticsSummaryModel.period_end == event_day,
                ),
            )
            await cleanup_session.execute(
                delete(AnalyticsSummaryModel).where(
                    AnalyticsSummaryModel.scope_type == "user",
                    AnalyticsSummaryModel.scope_id.in_([test_creator_id, test_assignee_id]),
                ),
            )
            await cleanup_session.commit()
        await php_client.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_php_task_created_assigns_to_assignee_or_leaves_unassigned() -> None:
    """TaskCreated attributes load to actual assignedTo and skips unassigned tasks."""
    import httpx

    from app.calculators.summary import SummaryCalculator
    from app.infrastructure.php_client import PHPClient

    engine = create_async_engine(MYSQL_DSN, pool_pre_ping=True)
    session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    project_id = 989_301
    board_id = 989_302
    col_todo = 989_310
    creator_id = 989_321
    assignee_id = 989_322
    task_from_payload = 989_331
    task_from_php = 989_332
    task_unassigned_payload = 989_333
    task_unassigned_php = 989_334
    event_day = dt.date(2031, 9, 10)

    async def php_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/task/{task_from_php}":
            return httpx.Response(
                200,
                json={
                    "item": {"id": task_from_php, "boardId": board_id, "assignedTo": assignee_id}
                },
            )
        if request.url.path == f"/task/{task_unassigned_php}":
            return httpx.Response(
                200,
                json={"item": {"id": task_unassigned_php, "boardId": board_id, "assignedTo": None}},
            )
        return httpx.Response(404, json={"error": "Not found"})

    php_client = PHPClient(
        base_url="http://webserver",
        transport=httpx.MockTransport(php_handler),
    )
    await php_client.connect()
    processor = build_default_event_processor(engine, php_client=php_client)

    try:
        await processor.process_event(
            {
                "event_id": "pr171-tc-1",
                "event_type": "TaskCreated",
                "entity_type": "Task",
                "entity_id": task_from_payload,
                "user_id": creator_id,
                "project_id": project_id,
                "board_id": board_id,
                "payload": {"column_id": col_todo, "assignedTo": assignee_id},
                "occurred_at": "2031-09-10 10:00:00",
            },
        )
        await processor.process_event(
            {
                "event_id": "pr171-tc-2",
                "event_type": "TaskCreated",
                "entity_type": "Task",
                "entity_id": task_from_php,
                "user_id": creator_id,
                "project_id": project_id,
                "board_id": board_id,
                "payload": {"column_id": col_todo},
                "occurred_at": "2031-09-10 10:05:00",
            },
        )
        await processor.process_event(
            {
                "event_id": "pr171-tc-3",
                "event_type": "TaskCreated",
                "entity_type": "Task",
                "entity_id": task_unassigned_payload,
                "user_id": creator_id,
                "project_id": project_id,
                "board_id": board_id,
                "payload": {"column_id": col_todo, "assignedTo": None},
                "occurred_at": "2031-09-10 10:10:00",
            },
        )
        await processor.process_event(
            {
                "event_id": "pr171-tc-4",
                "event_type": "TaskCreated",
                "entity_type": "Task",
                "entity_id": task_unassigned_php,
                "user_id": creator_id,
                "project_id": project_id,
                "board_id": board_id,
                "payload": {"column_id": col_todo},
                "occurred_at": "2031-09-10 10:15:00",
            },
        )

        async with session_factory() as session:
            load_repo = UserTaskLoadRepository(session)
            creator_loads = await load_repo.get_dynamics(
                user_id=creator_id,
                project_id=project_id,
                period_start=event_day,
                period_end=event_day,
            )
            assert creator_loads == []

            assignee_loads = await load_repo.get_dynamics(
                user_id=assignee_id,
                project_id=project_id,
                period_start=event_day,
                period_end=event_day,
            )
            assert len(assignee_loads) == 1
            assert assignee_loads[0].total_tasks == 2
            assert assignee_loads[0].active_tasks == 2
            assert assignee_loads[0].completed_tasks == 0

            summary_calc = SummaryCalculator(AnalyticsSummaryRepository(session))
            creator_summary = await summary_calc.calculate_user_summary(
                creator_id,
                period_start=event_day,
                period_end=event_day,
                use_cache=False,
            )
            assert creator_summary.total_tasks == 0
            assert creator_summary.active_tasks == 0
            assert creator_summary.total_actions == 4

            assignee_summary = await summary_calc.calculate_user_summary(
                assignee_id,
                period_start=event_day,
                period_end=event_day,
                use_cache=False,
            )
            assert assignee_summary.total_tasks == 2
            assert assignee_summary.active_tasks == 2

            project_summary = await summary_calc.calculate_project_summary(
                project_id,
                period_start=event_day,
                period_end=event_day,
                use_cache=False,
            )
            assert project_summary.total_tasks == 4
            assert project_summary.active_tasks == 4
    finally:
        async with session_factory() as cleanup_session:
            await cleanup_session.execute(
                delete(TaskDwellTimeModel).where(TaskDwellTimeModel.project_id == project_id),
            )
            await cleanup_session.execute(
                delete(UserTaskLoadModel).where(
                    UserTaskLoadModel.user_id.in_([creator_id, assignee_id]),
                ),
            )
            await cleanup_session.execute(
                delete(AnalyticsSummaryModel).where(
                    AnalyticsSummaryModel.period_start == event_day,
                    AnalyticsSummaryModel.period_end == event_day,
                ),
            )
            await cleanup_session.execute(
                delete(AnalyticsSummaryModel).where(
                    AnalyticsSummaryModel.scope_type == "system",
                    AnalyticsSummaryModel.scope_id.in_(
                        [
                            task_from_payload,
                            task_from_php,
                            task_unassigned_payload,
                            task_unassigned_php,
                        ]
                    ),
                ),
            )
            await cleanup_session.commit()
        await php_client.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_php_membership_and_board_created_events_update_task_load() -> None:
    """ProjectCreated, InvitationAccepted, CompanyCreated, and BoardCreated update task_load."""
    import httpx

    from app.calculators.task_load import TaskLoadCalculator
    from app.infrastructure.php_client import PHPClient

    engine = create_async_engine(MYSQL_DSN, pool_pre_ping=True)
    session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    project_id = 989_401
    company_id = 989_402
    owner_id = 989_411
    invited_user_id = 989_412
    board_1 = 989_421
    board_2 = 989_422
    event_day = dt.date(2031, 9, 12)

    state: dict[str, list[dict[str, int | str]]] = {
        "boards": [],
        "members": [{"userId": owner_id, "role": "owner"}],
    }

    async def php_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/project/{project_id}/board":
            return httpx.Response(200, json={"items": state["boards"]})
        if request.url.path == f"/project/{project_id}/member":
            return httpx.Response(200, json={"items": state["members"]})
        if request.url.path == f"/board/{board_1}/column":
            return httpx.Response(200, json={"items": []})
        if request.url.path == f"/board/{board_2}/column":
            return httpx.Response(200, json={"items": []})
        if request.url.path == "/task-priority":
            return httpx.Response(200, json={"items": []})
        if request.url.path == "/task":
            return httpx.Response(200, json={"items": []})
        return httpx.Response(404, json={"error": "Not found"})

    php_client = PHPClient(
        base_url="http://webserver",
        transport=httpx.MockTransport(php_handler),
    )
    await php_client.connect()
    processor = build_default_event_processor(engine, php_client=php_client)

    try:
        await processor.process_event(
            {
                "event_id": "pr171-mb-1",
                "event_type": "CompanyCreated",
                "entity_type": "Company",
                "entity_id": company_id,
                "user_id": owner_id,
                "company_id": company_id,
                "payload": {},
                "occurred_at": "2031-09-12 09:00:00",
            },
        )
        await processor.process_event(
            {
                "event_id": "pr171-mb-2",
                "event_type": "ProjectCreated",
                "entity_type": "Project",
                "entity_id": project_id,
                "user_id": owner_id,
                "project_id": project_id,
                "payload": {},
                "occurred_at": "2031-09-12 09:05:00",
            },
        )
        state["boards"] = [{"id": board_1, "projectId": project_id}]
        await processor.process_event(
            {
                "event_id": "pr171-mb-3",
                "event_type": "BoardCreated",
                "entity_type": "Board",
                "entity_id": board_1,
                "user_id": owner_id,
                "project_id": project_id,
                "board_id": board_1,
                "payload": {},
                "occurred_at": "2031-09-12 09:10:00",
            },
        )
        state["members"].append({"userId": invited_user_id, "role": "member"})
        await processor.process_event(
            {
                "event_id": "pr171-mb-4",
                "event_type": "InvitationAccepted",
                "entity_type": "Invitation",
                "entity_id": 55501,
                "user_id": invited_user_id,
                "project_id": project_id,
                "payload": {},
                "occurred_at": "2031-09-12 09:15:00",
            },
        )
        state["boards"].append({"id": board_2, "projectId": project_id})
        await processor.process_event(
            {
                "event_id": "pr171-mb-5",
                "event_type": "BoardCreated",
                "entity_type": "Board",
                "entity_id": board_2,
                "user_id": owner_id,
                "project_id": project_id,
                "board_id": board_2,
                "payload": {},
                "occurred_at": "2031-09-12 09:20:00",
            },
        )

        async with session_factory() as session:
            calc = TaskLoadCalculator(
                repository=UserTaskLoadRepository(session),
                summary_repository=AnalyticsSummaryRepository(session),
            )
            owner_company = await calc.calculate_user_company_membership(owner_id)
            assert owner_company.companies_count == 1
            assert owner_company.role_distribution == {"owner": 1}

            owner_proj = await calc.calculate_user_project_load(owner_id)
            assert owner_proj.active_projects_count == 1
            assert owner_proj.accessible_boards_count == 2

            invited_proj = await calc.calculate_user_project_load(invited_user_id)
            assert invited_proj.active_projects_count == 1
            assert invited_proj.accessible_boards_count == 2
    finally:
        async with session_factory() as cleanup_session:
            await cleanup_session.execute(
                delete(AnalyticsSummaryModel).where(
                    AnalyticsSummaryModel.period_start == event_day,
                    AnalyticsSummaryModel.period_end == event_day,
                ),
            )
            await cleanup_session.execute(
                delete(AnalyticsSummaryModel).where(
                    AnalyticsSummaryModel.scope_type == "user",
                    AnalyticsSummaryModel.scope_id.in_([owner_id, invited_user_id]),
                ),
            )
            await cleanup_session.commit()
        await php_client.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_php_project_membership_changes_recalculate_ktu() -> None:
    """ProjectMemberAdded, InvitationAccepted, and ProjectMemberRemoved recalculate KTU."""
    import httpx

    from app.infrastructure.php_client import PHPClient

    engine = create_async_engine(MYSQL_DSN, pool_pre_ping=True)
    session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    project_id = 989_501
    board_id = 989_502
    col_done = 989_511
    task_id = 989_521
    owner_id = 989_531
    member_added_id = 989_532
    member_invited_id = 989_533
    event_day = dt.date(2031, 9, 15)
    period_start = dt.date(2031, 9, 1)
    period_end = dt.date(2031, 9, 30)

    members_state: list[dict[str, int | str]] = [{"userId": owner_id, "role": "owner"}]

    async def php_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/project/{project_id}/board":
            return httpx.Response(200, json={"items": [{"id": board_id, "projectId": project_id}]})
        if request.url.path == f"/board/{board_id}/column":
            return httpx.Response(
                200,
                json={"items": [{"id": col_done, "name": "Done", "isFinal": True}]},
            )
        if request.url.path == f"/project/{project_id}/member":
            return httpx.Response(200, json={"items": list(members_state)})
        if request.url.path == "/task-priority":
            return httpx.Response(200, json={"items": []})
        if request.url.path == "/task" and request.url.params.get("boardId") == str(board_id):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": task_id,
                            "boardId": board_id,
                            "columnId": col_done,
                            "assignedTo": owner_id,
                            "createdAt": "2031-09-15T09:00:00Z",
                            "updatedAt": "2031-09-15T09:30:00Z",
                        },
                    ],
                },
            )
        if request.url.path == f"/task/{task_id}/sticker":
            return httpx.Response(
                200,
                json={"items": [{"id": 1, "name": "SP", "data": {"value": 8}}]},
            )
        return httpx.Response(404, json={"error": "Not found"})

    php_client = PHPClient(
        base_url="http://webserver",
        transport=httpx.MockTransport(php_handler),
    )
    await php_client.connect()
    processor = build_default_event_processor(engine, php_client=php_client)

    try:
        members_state.append({"userId": member_added_id, "role": "developer"})
        await processor.process_event(
            {
                "event_id": "pr171-ktu-1",
                "event_type": "ProjectMemberAdded",
                "entity_type": "Project",
                "entity_id": project_id,
                "user_id": owner_id,
                "project_id": project_id,
                "payload": {"user_id": member_added_id, "role": "developer"},
                "occurred_at": "2031-09-15 10:00:00",
            },
        )
        async with session_factory() as session:
            rows = await KtuRepository(session).get_by_project(
                project_id=project_id,
                period_start=period_start,
                period_end=period_end,
            )
            by_user = {row.user_id: row.ktu_value for row in rows}
            assert by_user == {owner_id: Decimal("100.00"), member_added_id: Decimal("0.00")}

        members_state.append({"userId": member_invited_id, "role": "member"})
        await processor.process_event(
            {
                "event_id": "pr171-ktu-2",
                "event_type": "InvitationAccepted",
                "entity_type": "Invitation",
                "entity_id": 66601,
                "user_id": member_invited_id,
                "project_id": project_id,
                "payload": {},
                "occurred_at": "2031-09-15 10:05:00",
            },
        )
        async with session_factory() as session:
            rows = await KtuRepository(session).get_by_project(
                project_id=project_id,
                period_start=period_start,
                period_end=period_end,
            )
            by_user = {row.user_id: row.ktu_value for row in rows}
            assert by_user == {
                owner_id: Decimal("100.00"),
                member_added_id: Decimal("0.00"),
                member_invited_id: Decimal("0.00"),
            }

        members_state[:] = [m for m in members_state if m["userId"] != member_added_id]
        await processor.process_event(
            {
                "event_id": "pr171-ktu-3",
                "event_type": "ProjectMemberRemoved",
                "entity_type": "Project",
                "entity_id": project_id,
                "user_id": owner_id,
                "project_id": project_id,
                "payload": {"user_id": member_added_id},
                "occurred_at": "2031-09-15 10:10:00",
            },
        )
        async with session_factory() as session:
            rows = await KtuRepository(session).get_by_project(
                project_id=project_id,
                period_start=period_start,
                period_end=period_end,
            )
            by_user = {row.user_id: row.ktu_value for row in rows}
            assert member_added_id not in by_user
            assert by_user == {owner_id: Decimal("100.00"), member_invited_id: Decimal("0.00")}
    finally:
        async with session_factory() as cleanup_session:
            await cleanup_session.execute(
                delete(KtuRecordModel).where(KtuRecordModel.project_id == project_id),
            )
            await cleanup_session.execute(
                delete(AnalyticsSummaryModel).where(
                    AnalyticsSummaryModel.period_start == event_day,
                    AnalyticsSummaryModel.period_end == event_day,
                ),
            )
            await cleanup_session.execute(
                delete(AnalyticsSummaryModel).where(
                    AnalyticsSummaryModel.scope_type == "user",
                    AnalyticsSummaryModel.scope_id.in_(
                        [owner_id, member_added_id, member_invited_id]
                    ),
                ),
            )
            await cleanup_session.commit()
        await php_client.close()
        await engine.dispose()
