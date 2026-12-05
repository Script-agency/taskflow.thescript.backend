from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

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


def build_default_event_processor(db_engine: AsyncEngine) -> EventProcessor:
    """Create EventProcessor with built-in DB handlers only (without PY-06 calculators).

    Missing calculators stay unregistered so the worker never acknowledges events
    whose handlers have not actually executed.
    """
    processor = EventProcessor()

    async def handle_dwell_time(payload: dict[str, Any]) -> None:
        task_id = payload.get("task_id")
        column_id = payload.get("new_column_id") or payload.get("column_id")
        project_id = payload.get("project_id")
        board_id = payload.get("board_id")
        if task_id is None or column_id is None or project_id is None or board_id is None:
            raise EventProcessingError(
                "dwell_time handler requires task_id, column_id, project_id and board_id"
            )

        now = datetime.now(UTC).replace(tzinfo=None)
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE analytics_task_dwell_time "
                    "SET left_at = :now, dwell_seconds = TIMESTAMPDIFF(SECOND, entered_at, :now) "
                    "WHERE task_id = :task_id AND left_at IS NULL"
                ),
                {"now": now, "task_id": int(task_id)},
            )
            await conn.execute(
                text(
                    "INSERT INTO analytics_task_dwell_time "
                    "(task_id, column_id, project_id, board_id, entered_at, user_id) "
                    "VALUES (:task_id, :column_id, :project_id, :board_id, :now, :user_id)"
                ),
                {
                    "task_id": int(task_id),
                    "column_id": int(column_id),
                    "project_id": int(project_id),
                    "board_id": int(board_id),
                    "now": now,
                    "user_id": payload.get("user_id"),
                },
            )

    async def handle_task_load(payload: dict[str, Any]) -> None:
        user_id = payload.get("assignee_id") or payload.get("user_id")
        if user_id is None:
            raise EventProcessingError("task_load handler requires assignee_id or user_id")

        project_id = payload.get("project_id")
        today = datetime.now(UTC).date()
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO analytics_user_task_load "
                    "(user_id, project_id, date, total_tasks, active_tasks, completed_tasks) "
                    "VALUES (:user_id, :project_id, :date, 1, 1, 0) "
                    "ON DUPLICATE KEY UPDATE total_tasks = total_tasks + 1"
                ),
                {"user_id": int(user_id), "project_id": project_id, "date": today},
            )

    processor.register_calculator("dwell_time", handle_dwell_time)
    processor.register_calculator("task_load", handle_task_load)
    return processor
