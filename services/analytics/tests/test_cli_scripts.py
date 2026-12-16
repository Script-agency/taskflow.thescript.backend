import datetime as dt
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select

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
from app.infrastructure.redis_client import RedisClient
from scripts import calculate_ktu, rebuild_analytics

TEST_PROJECT_1 = 996101
TEST_PROJECT_2 = 996102
TEST_BOARD_1 = 996201
TEST_COMPANY_1 = 996301
TEST_USER_1 = 996401
TEST_USER_2 = 996402
TEST_TASK_1 = 996501
TEST_TASK_2 = 996502


async def _cleanup_cli_test_rows() -> None:
    project_ids = [TEST_PROJECT_1, TEST_PROJECT_2]
    user_ids = [TEST_USER_1, TEST_USER_2]
    async with async_session_factory() as session:
        await session.execute(
            delete(ActionLogModel).where(ActionLogModel.project_id.in_(project_ids)),
        )
        await session.execute(
            delete(TaskDwellTimeModel).where(TaskDwellTimeModel.project_id.in_(project_ids)),
        )
        await session.execute(
            delete(UserTaskLoadModel).where(UserTaskLoadModel.user_id.in_(user_ids)),
        )
        await session.execute(
            delete(KtuRecordModel).where(KtuRecordModel.project_id.in_(project_ids)),
        )
        await session.execute(
            delete(AnalyticsSummaryModel).where(
                AnalyticsSummaryModel.scope_type.in_(["project", "board", "company", "user"]),
                AnalyticsSummaryModel.scope_id.in_(
                    [*project_ids, TEST_BOARD_1, TEST_COMPANY_1, *user_ids],
                ),
            ),
        )
        await session.commit()


@pytest_asyncio.fixture(autouse=True)
async def _isolated_cli_db() -> AsyncIterator[None]:
    await engine.dispose()
    await _cleanup_cli_test_rows()
    try:
        yield
    finally:
        await _cleanup_cli_test_rows()
        await engine.dispose()


def _make_mock_php_client(*, fail_projects: bool = False) -> PHPClient:
    async def handler(request: httpx.Request) -> httpx.Response:
        if fail_projects:
            return httpx.Response(503, json={"error": "PHP backend unavailable"})

        if request.url.path == "/project":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": TEST_PROJECT_1, "name": "Alpha"},
                        {"id": TEST_PROJECT_2, "name": "Beta"},
                    ],
                },
            )
        if request.url.path == f"/project/{TEST_PROJECT_1}/board":
            return httpx.Response(
                200,
                json={"items": [{"id": TEST_BOARD_1, "projectId": TEST_PROJECT_1}]},
            )
        if request.url.path == f"/project/{TEST_PROJECT_2}/board":
            return httpx.Response(
                200,
                json={"items": [{"id": TEST_BOARD_1 + 1, "projectId": TEST_PROJECT_2}]},
            )
        if request.url.path == f"/project/{TEST_PROJECT_1}/member":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"projectId": TEST_PROJECT_1, "userId": TEST_USER_1},
                        {"projectId": TEST_PROJECT_1, "userId": TEST_USER_2},
                    ],
                },
            )
        if request.url.path == f"/project/{TEST_PROJECT_2}/member":
            return httpx.Response(
                200,
                json={"items": [{"projectId": TEST_PROJECT_2, "userId": TEST_USER_2}]},
            )
        if request.url.path in (
            f"/board/{TEST_BOARD_1}/column",
            f"/board/{TEST_BOARD_1 + 1}/column",
        ):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": 10, "name": "To Do", "isFinal": False},
                        {"id": 99, "name": "Done", "isFinal": True},
                    ],
                },
            )
        if request.url.path == "/task-priority":
            return httpx.Response(200, json={"items": []})
        if request.url.path == "/task" and request.url.params.get("boardId") == str(TEST_BOARD_1):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": TEST_TASK_1,
                            "boardId": TEST_BOARD_1,
                            "columnId": 99,
                            "assignedTo": TEST_USER_1,
                            "completedAt": "2026-09-10T12:00:00Z",
                        },
                        {
                            "id": TEST_TASK_2,
                            "boardId": TEST_BOARD_1,
                            "columnId": 10,
                            "assignedTo": TEST_USER_2,
                            "createdAt": "2026-09-05T10:00:00Z",
                        },
                    ],
                },
            )
        if request.url.path == "/task" and request.url.params.get("boardId") == str(
            TEST_BOARD_1 + 1,
        ):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": TEST_TASK_2 + 10,
                            "boardId": TEST_BOARD_1 + 1,
                            "columnId": 99,
                            "assignedTo": TEST_USER_2,
                            "completedAt": "2026-09-12T15:00:00Z",
                        },
                    ],
                },
            )
        if request.url.path == f"/task/{TEST_TASK_1}/sticker":
            return httpx.Response(
                200,
                json={"items": [{"id": 1, "name": "SP", "data": {"value": 6}}]},
            )
        if request.url.path == f"/task/{TEST_TASK_2}/sticker":
            return httpx.Response(
                200,
                json={"items": [{"id": 2, "name": "SP", "data": {"value": 4}}]},
            )
        if request.url.path == f"/task/{TEST_TASK_2 + 10}/sticker":
            return httpx.Response(
                200,
                json={"items": [{"id": 3, "name": "SP", "data": {"value": 5}}]},
            )
        return httpx.Response(404, json={"error": "Not found"})

    return PHPClient(
        base_url="http://webserver",
        retry_backoff=0.01,
        transport=httpx.MockTransport(handler),
    )


def test_cli_argument_parsers_and_validation() -> None:
    """Validate CLI flags (--project-id, --from, --to, --project-id=X, --all) and exit codes."""
    rb_args = rebuild_analytics.parse_args(
        ["--project-id", "42", "--from", "2026-09-01", "--to", "2026-09-30", "--batch-size", "100"],
    )
    assert rb_args.project_id == 42
    assert rb_args.period_start == dt.date(2026, 9, 1)
    assert rb_args.period_end == dt.date(2026, 9, 30)
    assert rb_args.batch_size == 100

    with pytest.raises(SystemExit) as exc_rb_range:
        rebuild_analytics.parse_args(["--from", "2026-09-10", "--to", "2026-09-01"])
    assert exc_rb_range.value.code == 2

    ktu_single = calculate_ktu.parse_args(
        ["--project-id=42", "--from", "2026-09-01", "--to", "2026-09-30"],
    )
    assert ktu_single.project_id == 42
    assert ktu_single.all_projects is False
    assert ktu_single.period_start == dt.date(2026, 9, 1)
    assert ktu_single.period_end == dt.date(2026, 9, 30)

    ktu_all = calculate_ktu.parse_args(["--all"])
    assert ktu_all.all_projects is True
    assert ktu_all.project_id is None

    with pytest.raises(SystemExit) as exc_ktu_missing:
        calculate_ktu.parse_args([])
    assert exc_ktu_missing.value.code == 2

    with pytest.raises(SystemExit) as exc_ktu_conflict:
        calculate_ktu.parse_args(["--project-id=1", "--all"])
    assert exc_ktu_conflict.value.code == 2


@pytest.mark.asyncio
async def test_rebuild_analytics_script_replays_events_and_prints_progress(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify rebuild_analytics.run_rebuild recalculates MySQL tables and outputs progress."""
    async with async_session_factory() as session:
        session.add_all(
            [
                ActionLogModel(
                    user_id=TEST_USER_1,
                    action_type="TaskCreated",
                    entity_type="Task",
                    entity_id=TEST_TASK_1,
                    project_id=TEST_PROJECT_1,
                    board_id=TEST_BOARD_1,
                    company_id=TEST_COMPANY_1,
                    metadata_={"column_id": 10, "assignedTo": TEST_USER_1},
                    created_at=dt.datetime(2026, 9, 10, 9, 0, 0),
                ),
                ActionLogModel(
                    user_id=TEST_USER_1,
                    action_type="TaskMovedToColumn",
                    entity_type="Task",
                    entity_id=TEST_TASK_1,
                    project_id=TEST_PROJECT_1,
                    board_id=TEST_BOARD_1,
                    company_id=TEST_COMPANY_1,
                    metadata_={"oldColumnId": 10, "newColumnId": 99},
                    created_at=dt.datetime(2026, 9, 10, 11, 0, 0),
                ),
            ],
        )
        await session.commit()

    redis_url = os.getenv("REDIS_URL", "redis://cache:6379/0")
    redis_client = RedisClient(redis_url=redis_url)
    await redis_client.connect()
    php_client = _make_mock_php_client()

    try:
        result = await rebuild_analytics.run_rebuild(
            project_id=TEST_PROJECT_1,
            period_start=dt.date(2026, 9, 1),
            period_end=dt.date(2026, 9, 30),
            batch_size=50,
            db_engine=engine,
            redis_client=redis_client,
            php_client=php_client,
        )
    finally:
        await php_client.close()
        await redis_client.close()

    captured = capsys.readouterr().out
    assert "[1/4] Starting analytics rebuild" in captured
    assert "[4/4] Rebuild finished (completed)" in captured
    assert result.status == "completed"
    assert result.processed_events == 2
    assert result.dwell_time_records == 2

    async with async_session_factory() as session:
        dwell_rows = (
            await session.scalars(
                select(TaskDwellTimeModel).where(TaskDwellTimeModel.project_id == TEST_PROJECT_1),
            )
        ).all()
        assert len(dwell_rows) == 2


@pytest.mark.asyncio
async def test_calculate_ktu_script_single_all_and_failure_reporting(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify calculate_ktu.run_calculate_ktu works for --project-id=X, --all, and PHP errors."""
    php_client = _make_mock_php_client()
    await php_client.connect()
    try:
        single_summary = await calculate_ktu.run_calculate_ktu(
            project_id=TEST_PROJECT_1,
            period_start=dt.date(2026, 9, 1),
            period_end=dt.date(2026, 9, 30),
            db_engine=engine,
            php_client=php_client,
        )
        assert single_summary.projects_total == 1
        assert single_summary.projects_succeeded == 1
        assert single_summary.projects_failed == 0
        assert single_summary.records_written == 2

        all_summary = await calculate_ktu.run_calculate_ktu(
            all_projects=True,
            period_start=dt.date(2026, 9, 1),
            period_end=dt.date(2026, 9, 30),
            db_engine=engine,
            php_client=php_client,
        )
        assert all_summary.projects_total == 2
        assert all_summary.projects_succeeded == 2
        assert all_summary.projects_failed == 0
        assert all_summary.records_written == 3
    finally:
        await php_client.close()

    out = capsys.readouterr().out
    assert "[1/3] Connecting to MySQL and PHP API" in out
    assert "[3/3] KTU calculation finished" in out

    failing_php = _make_mock_php_client(fail_projects=True)
    await failing_php.connect()
    try:
        failed_summary = await calculate_ktu.run_calculate_ktu(
            project_id=TEST_PROJECT_1,
            period_start=dt.date(2026, 9, 1),
            period_end=dt.date(2026, 9, 30),
            db_engine=engine,
            php_client=failing_php,
        )
        assert failed_summary.projects_failed == 1
    finally:
        await failing_php.close()

    async with async_session_factory() as session:
        p1_rows = (
            await session.scalars(
                select(KtuRecordModel)
                .where(KtuRecordModel.project_id == TEST_PROJECT_1)
                .order_by(KtuRecordModel.user_id),
            )
        ).all()
        assert [(r.user_id, r.ktu_value) for r in p1_rows] == [
            (TEST_USER_1, Decimal("60.00")),
            (TEST_USER_2, Decimal("0.00")),
        ]

        p2_rows = (
            await session.scalars(
                select(KtuRecordModel).where(KtuRecordModel.project_id == TEST_PROJECT_2),
            )
        ).all()
        assert [(r.user_id, r.ktu_value) for r in p2_rows] == [
            (TEST_USER_2, Decimal("100.00")),
        ]


def test_cli_scripts_subprocess_invocation_and_exit_codes() -> None:
    """Verify `python scripts/rebuild_analytics.py` and `calculate_ktu.py` run in container."""
    app_dir = Path(__file__).resolve().parents[1]
    env = os.environ.copy()

    rb_proc = subprocess.run(
        [
            sys.executable,
            "scripts/rebuild_analytics.py",
            f"--project-id={TEST_PROJECT_1}",
            "--from",
            "2026-09-01",
            "--to",
            "2026-09-30",
            "--skip-php",
        ],
        cwd=app_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert rb_proc.returncode == 0, rb_proc.stderr
    assert "[4/4] Rebuild finished (completed)" in rb_proc.stdout

    rb_bad = subprocess.run(
        [
            sys.executable,
            "scripts/rebuild_analytics.py",
            "--from",
            "2026-09-10",
            "--to",
            "2026-09-01",
        ],
        cwd=app_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert rb_bad.returncode == 2

    ktu_bad = subprocess.run(
        [sys.executable, "scripts/calculate_ktu.py"],
        cwd=app_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ktu_bad.returncode == 2
    assert "one of the arguments --project-id --all is required" in ktu_bad.stderr
