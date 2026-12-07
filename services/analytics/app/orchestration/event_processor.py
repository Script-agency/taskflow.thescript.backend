from __future__ import annotations

import calendar
import datetime as dt
import logging
from collections.abc import Awaitable, Callable
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.infrastructure.db import TaskDwellTimeModel
from app.infrastructure.repositories import (
    AnalyticsSummaryRepository,
    KtuRepository,
    ScopeType,
    TaskDwellTimeRepository,
    UserTaskLoadRepository,
)

logger = logging.getLogger(__name__)

CalculatorHandler = Callable[[dict[str, Any]], Awaitable[None]]

EVENT_CALCULATOR_ROUTES: dict[str, tuple[str, ...]] = {
    "task_created": ("task_load", "summary"),
    "task_updated": ("task_load", "summary"),
    "task_moved": ("dwell_time", "task_load", "summary"),
    "task_completed": ("dwell_time", "task_load", "ktu", "summary"),
    "task_reopened": ("dwell_time", "task_load", "ktu", "summary"),
    "task_deleted": ("task_load", "summary"),
    "task_assigned": ("task_load", "summary"),
    "comment_added": ("ktu", "summary"),
    "rebuild_requested": ("dwell_time", "task_load", "ktu", "summary"),
}


class EventProcessingError(RuntimeError):
    """Base error raised when an event cannot be processed."""


class UnroutableEventError(EventProcessingError):
    """Raised when an event has no valid event_type or configured route."""


class HandlerNotRegisteredError(EventProcessingError):
    """Raised when one or more target calculators are not registered."""


class EventProcessor:
    def __init__(
        self,
        calculators: dict[str, CalculatorHandler] | None = None,
        routes: dict[str, tuple[str, ...]] | None = None,
    ) -> None:
        self._calculators: dict[str, CalculatorHandler] = dict(calculators) if calculators else {}
        self._routes: dict[str, tuple[str, ...]] = routes or EVENT_CALCULATOR_ROUTES

    def register_calculator(self, name: str, handler: CalculatorHandler) -> None:
        self._calculators[name] = handler

    @property
    def registered_calculators(self) -> tuple[str, ...]:
        return tuple(self._calculators.keys())

    async def process_event(self, payload: dict[str, Any]) -> list[str]:
        if payload.get("__invalid_json__"):
            logger.warning("Skipping invalid JSON event: %s", payload.get("raw"))
            return []

        event_type = payload.get("event_type") or payload.get("event")
        if not isinstance(event_type, str) or not event_type:
            raise UnroutableEventError(f"Event missing event_type: {payload}")

        target_calculators = self._routes.get(event_type)
        if not target_calculators:
            raise UnroutableEventError(f"No route configured for event_type={event_type}")

        missing = [name for name in target_calculators if name not in self._calculators]
        if missing:
            raise HandlerNotRegisteredError(
                f"Calculators {missing} are not registered for event_type={event_type}"
            )

        executed: list[str] = []
        for calc_name in target_calculators:
            handler = self._calculators[calc_name]
            await handler(payload)
            executed.append(calc_name)

        return executed


def _get_int(payload: dict[str, Any], *keys: str) -> int | None:
    for key in keys:
        value = payload.get(key)
        if value is None or isinstance(value, bool):
            continue
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.strip():
            try:
                return int(value.strip())
            except ValueError as exc:
                raise EventProcessingError(f"Invalid integer field {key}={value!r}") from exc
    return None


def _get_decimal(payload: dict[str, Any], *keys: str, default: Decimal) -> Decimal:
    for key in keys:
        value = payload.get(key)
        if value is None or isinstance(value, bool):
            continue
        try:
            return Decimal(str(value).strip())
        except (InvalidOperation, ValueError) as exc:
            raise EventProcessingError(f"Invalid decimal field {key}={value!r}") from exc
    return default


def _get_event_datetime(payload: dict[str, Any]) -> dt.datetime:
    for key in ("occurred_at", "timestamp", "created_at", "event_time"):
        value = payload.get(key)
        if value is None:
            continue
        if isinstance(value, dt.datetime):
            if value.tzinfo is not None:
                value = value.astimezone(dt.UTC).replace(tzinfo=None)
            return value.replace(microsecond=0)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return dt.datetime.fromtimestamp(value, tz=dt.UTC).replace(
                tzinfo=None,
                microsecond=0,
            )
        if isinstance(value, str) and value.strip():
            raw = value.strip().replace("Z", "+00:00")
            try:
                parsed = dt.datetime.fromisoformat(raw)
            except ValueError:
                continue
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone(dt.UTC).replace(tzinfo=None)
            return parsed.replace(microsecond=0)
    return dt.datetime.now(dt.UTC).replace(tzinfo=None, microsecond=0)


def _get_date(payload: dict[str, Any], *keys: str) -> dt.date | None:
    for key in keys:
        value = payload.get(key)
        if value is None:
            continue
        if isinstance(value, dt.datetime):
            return value.date()
        if isinstance(value, dt.date):
            return value
        if isinstance(value, str) and value.strip():
            try:
                return dt.date.fromisoformat(value.strip()[:10])
            except ValueError as exc:
                raise EventProcessingError(f"Invalid date field {key}={value!r}") from exc
    return None


def build_default_event_processor(db_engine: AsyncEngine) -> EventProcessor:
    """Create EventProcessor wired with all 4 calculators using PY-06 repositories."""
    session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    processor = EventProcessor()

    async def handle_dwell_time(payload: dict[str, Any]) -> None:
        event_type = str(payload.get("event_type") or payload.get("event") or "")
        task_id = _get_int(payload, "task_id", "taskId")
        if event_type == "rebuild_requested" and task_id is None:
            return
        if task_id is None:
            raise EventProcessingError("dwell_time handler requires task_id")

        old_column_id = _get_int(
            payload,
            "old_column_id",
            "oldColumnId",
            "from_column_id",
            "fromColumnId",
        )
        new_column_id = _get_int(
            payload,
            "new_column_id",
            "newColumnId",
            "to_column_id",
            "toColumnId",
            "column_id",
            "columnId",
        )
        project_id = _get_int(payload, "project_id", "projectId")
        board_id = _get_int(payload, "board_id", "boardId")
        user_id = _get_int(payload, "user_id", "userId", "assignee_id", "assigneeId")
        event_dt = _get_event_datetime(payload)

        async with session_factory() as session:
            repo = TaskDwellTimeRepository(session)

            if old_column_id is not None:
                await repo.close_interval(
                    task_id=task_id,
                    column_id=old_column_id,
                    left_at=event_dt,
                )
            else:
                open_stmt = (
                    select(TaskDwellTimeModel)
                    .where(
                        TaskDwellTimeModel.task_id == task_id,
                        TaskDwellTimeModel.left_at.is_(None),
                    )
                    .order_by(TaskDwellTimeModel.entered_at.desc(), TaskDwellTimeModel.id.desc())
                    .limit(1)
                )
                open_row = await session.scalar(open_stmt)
                if open_row is not None:
                    await repo.close_interval(
                        task_id=task_id,
                        column_id=open_row.column_id,
                        left_at=event_dt,
                        interval_id=open_row.id,
                    )

            if event_type != "task_completed" and (
                new_column_id is None or project_id is None or board_id is None
            ):
                raise EventProcessingError(
                    "dwell_time handler requires column_id, project_id and board_id"
                )

            if new_column_id is not None and project_id is not None and board_id is not None:
                await repo.open_interval(
                    task_id=task_id,
                    column_id=new_column_id,
                    project_id=project_id,
                    board_id=board_id,
                    entered_at=event_dt,
                    user_id=user_id,
                )

            await session.commit()

    async def handle_task_load(payload: dict[str, Any]) -> None:
        event_type = str(payload.get("event_type") or payload.get("event") or "")
        user_id = _get_int(payload, "assignee_id", "assigneeId", "user_id", "userId")
        if event_type == "rebuild_requested" and user_id is None:
            return
        if user_id is None:
            raise EventProcessingError("task_load handler requires assignee_id or user_id")

        project_id = _get_int(payload, "project_id", "projectId")
        event_date = _get_event_datetime(payload).date()

        async def _update_slice(
            repo: UserTaskLoadRepository,
            target_project_id: int | None,
        ) -> None:
            existing_rows = await repo.get_dynamics(
                user_id=user_id,
                project_id=target_project_id,
                period_start=event_date,
                period_end=event_date,
            )
            current = existing_rows[0] if existing_rows else None
            total = current.total_tasks if current is not None else 0
            active = current.active_tasks if current is not None else 0
            completed = current.completed_tasks if current is not None else 0

            if event_type in {"task_created", "task_assigned"}:
                total += 1
                active += 1
            elif event_type == "task_completed":
                total = max(total, active + completed, 1)
                active = max(active - 1, 0)
                completed += 1
            elif event_type == "task_reopened":
                total = max(total, 1)
                active += 1
                completed = max(completed - 1, 0)
            elif event_type == "task_deleted":
                total = max(total - 1, 0)
                active = max(active - 1, 0)
            elif current is None:
                total = 1
                active = 1

            await repo.upsert_daily_load(
                user_id=user_id,
                project_id=target_project_id,
                date=event_date,
                total_tasks=total,
                active_tasks=active,
                completed_tasks=completed,
            )

        async with session_factory() as session:
            repo = UserTaskLoadRepository(session)
            await _update_slice(repo, project_id)
            if project_id is not None:
                await _update_slice(repo, None)
            await session.commit()

    async def handle_ktu(payload: dict[str, Any]) -> None:
        event_type = str(payload.get("event_type") or payload.get("event") or "")
        user_id = _get_int(payload, "assignee_id", "assigneeId", "user_id", "userId")
        project_id = _get_int(payload, "project_id", "projectId")
        if event_type == "rebuild_requested" and (user_id is None or project_id is None):
            return
        if user_id is None or project_id is None:
            raise EventProcessingError("ktu handler requires project_id and assignee_id or user_id")

        event_dt = _get_event_datetime(payload)
        event_date = event_dt.date()
        last_day = calendar.monthrange(event_date.year, event_date.month)[1]
        period_start = _get_date(payload, "period_start", "periodStart") or event_date.replace(
            day=1
        )
        period_end = _get_date(payload, "period_end", "periodEnd") or event_date.replace(
            day=last_day
        )

        default_sp = (
            Decimal("1.00") if event_type in {"task_completed", "task_reopened"} else Decimal("0")
        )
        sp_delta = _get_decimal(
            payload,
            "story_points",
            "storyPoints",
            "sp",
            default=default_sp,
        )

        async with session_factory() as session:
            repo = KtuRepository(session)
            existing_rows = await repo.get_by_project(
                project_id=project_id,
                period_start=period_start,
                period_end=period_end,
            )
            user_sp_map: dict[int, Decimal] = {
                row.user_id: Decimal(row.user_sp_sum)
                for row in existing_rows
                if row.period_start == period_start and row.period_end == period_end
            }

            current_sp = user_sp_map.get(user_id, Decimal("0.00"))
            if event_type == "task_reopened":
                user_sp_map[user_id] = max(current_sp - sp_delta, Decimal("0.00"))
            else:
                user_sp_map[user_id] = current_sp + sp_delta

            total_sp = sum(user_sp_map.values(), Decimal("0.00"))
            for uid, u_sp in user_sp_map.items():
                ktu_value = (
                    ((u_sp / total_sp) * Decimal("100")).quantize(Decimal("0.01"))
                    if total_sp > 0
                    else Decimal("0.00")
                )
                await repo.upsert_ktu(
                    user_id=uid,
                    project_id=project_id,
                    period_start=period_start,
                    period_end=period_end,
                    user_sp_sum=u_sp.quantize(Decimal("0.01")),
                    total_sp_sum=total_sp.quantize(Decimal("0.01")),
                    ktu_value=ktu_value,
                    calculated_at=event_dt,
                )

            await session.commit()

    async def handle_summary(payload: dict[str, Any]) -> None:
        event_type = str(payload.get("event_type") or payload.get("event") or "")
        event_dt = _get_event_datetime(payload)
        event_date = event_dt.date()

        scopes: list[tuple[ScopeType, int]] = [("system", 0)]
        company_id = _get_int(payload, "company_id", "companyId")
        project_id = _get_int(payload, "project_id", "projectId")
        board_id = _get_int(payload, "board_id", "boardId")
        user_id = _get_int(payload, "user_id", "userId", "assignee_id", "assigneeId")

        if company_id is not None:
            scopes.append(("company", company_id))
        if project_id is not None:
            scopes.append(("project", project_id))
        if board_id is not None:
            scopes.append(("board", board_id))
        if user_id is not None:
            scopes.append(("user", user_id))

        deltas: dict[str, Decimal] = {
            "total_actions": Decimal("1"),
            f"actions.{event_type}": Decimal("1"),
        }
        if event_type == "task_created":
            deltas["total_tasks"] = Decimal("1")
            deltas["active_tasks"] = Decimal("1")
        elif event_type == "task_completed":
            deltas["completed_tasks"] = Decimal("1")
            deltas["active_tasks"] = Decimal("-1")
        elif event_type == "task_reopened":
            deltas["active_tasks"] = Decimal("1")
            deltas["completed_tasks"] = Decimal("-1")
        elif event_type == "task_deleted":
            deltas["active_tasks"] = Decimal("-1")

        async with session_factory() as session:
            repo = AnalyticsSummaryRepository(session)
            for scope_type, scope_id in scopes:
                existing_rows = await repo.get_summary(
                    scope_type=scope_type,
                    scope_id=scope_id,
                    period_start=event_date,
                    period_end=event_date,
                )
                existing_by_key = {
                    row.metric_key: Decimal(row.metric_value) for row in existing_rows
                }
                for metric_key, delta in deltas.items():
                    new_value = max(
                        existing_by_key.get(metric_key, Decimal("0")) + delta,
                        Decimal("0"),
                    )
                    await repo.upsert_summary(
                        scope_type=scope_type,
                        scope_id=scope_id,
                        metric_key=metric_key,
                        metric_value=new_value,
                        period_start=event_date,
                        period_end=event_date,
                        calculated_at=event_dt,
                    )

            await session.commit()

    processor.register_calculator("dwell_time", handle_dwell_time)
    processor.register_calculator("task_load", handle_task_load)
    processor.register_calculator("ktu", handle_ktu)
    processor.register_calculator("summary", handle_summary)
    return processor
