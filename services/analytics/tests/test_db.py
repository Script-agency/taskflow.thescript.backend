import datetime as dt
from decimal import Decimal

import pytest
from sqlalchemy import delete, select

from app.infrastructure.db import (
    ActionLogModel,
    AnalyticsSummaryModel,
    Base,
    KtuRecordModel,
    TaskDwellTimeModel,
    UserTaskLoadModel,
    async_session_factory,
    engine,
)


def test_orm_metadata_contains_all_analytics_tables() -> None:
    """Проверяет регистрацию всех 5 таблиц аналитики в метаданных SQLAlchemy."""
    expected_tables = {
        "analytics_action_log",
        "analytics_task_dwell_time",
        "analytics_user_task_load",
        "analytics_ktu_records",
        "analytics_summary",
    }
    assert expected_tables.issubset(Base.metadata.tables.keys())


@pytest.mark.asyncio
async def test_db_models_smoke_roundtrip() -> None:
    """Проверяет запись и чтение всех 5 ORM-моделей в отдельной async-сессии MySQL."""
    now = dt.datetime(2026, 12, 6, 12, 0, 0)
    today = dt.date(2026, 12, 6)
    period_start = dt.date(2026, 12, 1)
    period_end = dt.date(2026, 12, 31)

    action = ActionLogModel(
        user_id=999001,
        action_type="task.created",
        entity_type="task",
        entity_id=101,
        project_id=10,
        board_id=20,
        company_id=30,
        metadata_={"source": "smoke_test"},
        created_at=now,
    )
    dwell = TaskDwellTimeModel(
        task_id=101,
        column_id=5,
        project_id=10,
        board_id=20,
        entered_at=now,
        left_at=None,
        dwell_seconds=None,
        user_id=999001,
    )
    load = UserTaskLoadModel(
        user_id=999001,
        project_id=10,
        date=today,
        total_tasks=5,
        active_tasks=3,
        completed_tasks=2,
    )
    ktu = KtuRecordModel(
        user_id=999001,
        project_id=10,
        period_start=period_start,
        period_end=period_end,
        user_sp_sum=Decimal("10.50"),
        total_sp_sum=Decimal("42.00"),
        ktu_value=Decimal("25.00"),
        calculated_at=now,
    )
    summary = AnalyticsSummaryModel(
        scope_type="project",
        scope_id=10,
        metric_key="tasks_completed",
        metric_value=Decimal("12.0000"),
        period_start=period_start,
        period_end=period_end,
        calculated_at=now,
    )

    committed = False
    action_id = dwell_id = load_id = ktu_id = summary_id = 0

    try:
        async with async_session_factory() as write_session:
            write_session.add_all([action, dwell, load, ktu, summary])
            await write_session.flush()
            action_id = action.id
            dwell_id = dwell.id
            load_id = load.id
            ktu_id = ktu.id
            summary_id = summary.id
            await write_session.commit()
            committed = True

        async with async_session_factory() as read_session:
            saved_action = await read_session.scalar(
                select(ActionLogModel).where(ActionLogModel.id == action_id)
            )
            saved_dwell = await read_session.scalar(
                select(TaskDwellTimeModel).where(TaskDwellTimeModel.id == dwell_id)
            )
            saved_load = await read_session.scalar(
                select(UserTaskLoadModel).where(UserTaskLoadModel.id == load_id)
            )
            saved_ktu = await read_session.scalar(
                select(KtuRecordModel).where(KtuRecordModel.id == ktu_id)
            )
            saved_summary = await read_session.scalar(
                select(AnalyticsSummaryModel).where(AnalyticsSummaryModel.id == summary_id)
            )

        assert saved_action is not None
        assert saved_action.user_id == 999001
        assert saved_action.action_type == "task.created"
        assert saved_action.entity_type == "task"
        assert saved_action.entity_id == 101
        assert saved_action.project_id == 10
        assert saved_action.board_id == 20
        assert saved_action.company_id == 30
        assert saved_action.metadata_ == {"source": "smoke_test"}
        assert saved_action.created_at == now

        assert saved_dwell is not None
        assert saved_dwell.task_id == 101
        assert saved_dwell.column_id == 5
        assert saved_dwell.project_id == 10
        assert saved_dwell.board_id == 20
        assert saved_dwell.entered_at == now
        assert saved_dwell.left_at is None
        assert saved_dwell.dwell_seconds is None
        assert saved_dwell.user_id == 999001

        assert saved_load is not None
        assert saved_load.user_id == 999001
        assert saved_load.project_id == 10
        assert saved_load.date == today
        assert saved_load.total_tasks == 5
        assert saved_load.active_tasks == 3
        assert saved_load.completed_tasks == 2

        assert saved_ktu is not None
        assert saved_ktu.user_id == 999001
        assert saved_ktu.project_id == 10
        assert saved_ktu.period_start == period_start
        assert saved_ktu.period_end == period_end
        assert saved_ktu.user_sp_sum == Decimal("10.50")
        assert saved_ktu.total_sp_sum == Decimal("42.00")
        assert saved_ktu.ktu_value == Decimal("25.00")
        assert saved_ktu.calculated_at == now

        assert saved_summary is not None
        assert saved_summary.scope_type == "project"
        assert saved_summary.scope_id == 10
        assert saved_summary.metric_key == "tasks_completed"
        assert saved_summary.metric_value == Decimal("12.0000")
        assert saved_summary.period_start == period_start
        assert saved_summary.period_end == period_end
        assert saved_summary.calculated_at == now
    finally:
        try:
            if committed:
                async with async_session_factory() as cleanup_session:
                    await cleanup_session.execute(
                        delete(ActionLogModel).where(ActionLogModel.id == action_id)
                    )
                    await cleanup_session.execute(
                        delete(TaskDwellTimeModel).where(TaskDwellTimeModel.id == dwell_id)
                    )
                    await cleanup_session.execute(
                        delete(UserTaskLoadModel).where(UserTaskLoadModel.id == load_id)
                    )
                    await cleanup_session.execute(
                        delete(KtuRecordModel).where(KtuRecordModel.id == ktu_id)
                    )
                    await cleanup_session.execute(
                        delete(AnalyticsSummaryModel).where(AnalyticsSummaryModel.id == summary_id)
                    )
                    await cleanup_session.commit()
        finally:
            await engine.dispose()
