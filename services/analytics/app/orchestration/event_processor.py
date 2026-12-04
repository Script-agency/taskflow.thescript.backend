from __future__ import annotations

import importlib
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
            logger.warning("Event missing event_type: %s", payload)
            return []

        target_calculators = self._routes.get(event_type)
        if not target_calculators:
            logger.info("No route configured for event_type=%s", event_type)
            return []

        missing = [name for name in target_calculators if name not in self._calculators]
        if missing:
            raise RuntimeError(
                f"Calculators {missing} are not registered for event_type={event_type}"
            )

        executed: list[str] = []
        for calc_name in target_calculators:
            handler = self._calculators[calc_name]
            await handler(payload)
            executed.append(calc_name)

        return executed


def _load_external_calculator(module_path: str, class_name: str, db_engine: AsyncEngine) -> Any:
    try:
        module = importlib.import_module(module_path)
        cls = getattr(module, class_name)
        return cls(db_engine)
    except (ImportError, AttributeError, TypeError):
        return None


def build_default_event_processor(db_engine: AsyncEngine) -> EventProcessor:
    """Создаёт EventProcessor с калькуляторами PY-06 или встроенными БД-обработчиками."""
    processor = EventProcessor()

    dwell_calc = _load_external_calculator(
        "app.calculators.dwell_time", "DwellTimeCalculator", db_engine
    )
    load_calc = _load_external_calculator(
        "app.calculators.task_load", "TaskLoadCalculator", db_engine
    )
    ktu_calc = _load_external_calculator("app.calculators.ktu", "KtuCalculator", db_engine)
    summary_calc = _load_external_calculator(
        "app.calculators.summary", "SummaryCalculator", db_engine
    )

    async def handle_dwell_time(payload: dict[str, Any]) -> None:
        if dwell_calc is not None and hasattr(dwell_calc, "handle_event"):
            await dwell_calc.handle_event(payload)
            return

        task_id = payload.get("task_id")
        column_id = payload.get("new_column_id") or payload.get("column_id")
        project_id = payload.get("project_id")
        board_id = payload.get("board_id")
        if task_id is None or column_id is None or project_id is None or board_id is None:
            return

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
        if load_calc is not None and hasattr(load_calc, "handle_event"):
            await load_calc.handle_event(payload)
            return

        user_id = payload.get("assignee_id") or payload.get("user_id")
        if user_id is None:
            return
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

    async def handle_ktu(payload: dict[str, Any]) -> None:
        if ktu_calc is not None and hasattr(ktu_calc, "handle_event"):
            await ktu_calc.handle_event(payload)
            return
        logger.debug("KTU calculation triggered for payload=%s", payload)

    async def handle_summary(payload: dict[str, Any]) -> None:
        if summary_calc is not None and hasattr(summary_calc, "handle_event"):
            await summary_calc.handle_event(payload)
            return
        logger.debug("Summary calculation triggered for payload=%s", payload)

    processor.register_calculator("dwell_time", handle_dwell_time)
    processor.register_calculator("task_load", handle_task_load)
    processor.register_calculator("ktu", handle_ktu)
    processor.register_calculator("summary", handle_summary)
    return processor
