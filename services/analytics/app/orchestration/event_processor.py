from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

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
        self._calculators: dict[str, CalculatorHandler] = calculators or {}
        self._routes: dict[str, tuple[str, ...]] = routes or EVENT_CALCULATOR_ROUTES

    def register_calculator(self, name: str, handler: CalculatorHandler) -> None:
        self._calculators[name] = handler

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

        executed: list[str] = []
        for calc_name in target_calculators:
            handler = self._calculators.get(calc_name)
            if handler is None:
                logger.debug("Calculator '%s' is not registered yet for event_type=%s", calc_name, event_type)
                continue
            await handler(payload)
            executed.append(calc_name)

        return executed