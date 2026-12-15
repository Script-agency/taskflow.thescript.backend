import datetime as dt
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

from app.infrastructure.db import TaskDwellTimeModel
from app.infrastructure.repositories import ColumnDwellStats, TaskDwellTimeRepository
from app.schemas import DwellTimeItem, format_dwell_human

__all__ = [
    "ColumnDwellTimeDto",
    "DwellTimeCalculator",
    "format_dwell_human",
]

_EVENT_TASK_CREATED = "TaskCreated"
_EVENT_TASK_MOVED = "TaskMovedToColumn"


@dataclass(frozen=True)
class ColumnDwellTimeDto:
    """Агрегированная статистика времени нахождения задач в колонке."""

    column_id: int
    column_name: str
    avg_dwell_seconds: int | None
    avg_dwell_human: str
    task_count: int
    total_dwell_seconds: int | None = None

    def to_schema(self) -> DwellTimeItem:
        """Преобразует DTO калькулятора в Pydantic-схему ответа API."""
        return DwellTimeItem(
            columnId=self.column_id,
            columnName=self.column_name,
            avgDwellSeconds=self.avg_dwell_seconds,
            avgDwellHuman=self.avg_dwell_human,
            taskCount=self.task_count,
        )


def _normalize_datetime(value: dt.datetime | str | None) -> dt.datetime:
    """Приводит дату/время события к naive UTC с точностью до секунд."""
    if value is None:
        return dt.datetime.now(dt.UTC).replace(tzinfo=None, microsecond=0)
    if isinstance(value, dt.datetime):
        if value.tzinfo is not None:
            value = value.astimezone(dt.UTC).replace(tzinfo=None)
        return value.replace(microsecond=0)
    if isinstance(value, str) and value.strip():
        raw = value.strip().replace("Z", "+00:00")
        try:
            parsed = dt.datetime.fromisoformat(raw)
        except ValueError as exc:
            raise ValueError(f"Invalid datetime value: {value!r}") from exc
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(dt.UTC).replace(tzinfo=None)
        return parsed.replace(microsecond=0)
    raise ValueError(f"Unsupported datetime value: {value!r}")


def _normalize_period_bound(
    value: dt.datetime | dt.date | None,
) -> dt.datetime | dt.date | None:
    """Нормализует границу периода (aware datetime -> naive UTC, date без изменений)."""
    if isinstance(value, dt.datetime):
        return _normalize_datetime(value)
    return value


def _parse_int(source: Mapping[str, Any], key: str) -> int | None:
    """Извлекает опциональное целое поле по точному ключу."""
    value = source.get(key)
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"Invalid integer field {key}={value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return int(value.strip())
        except ValueError as exc:
            raise ValueError(f"Invalid integer field {key}={value!r}") from exc
    raise ValueError(f"Invalid integer field {key}={value!r}")


def _require_int(source: Mapping[str, Any], key: str) -> int:
    """Извлекает обязательное целое поле по точному ключу или бросает ValueError."""
    value = _parse_int(source, key)
    if value is None:
        raise ValueError(f"Missing required field: {key}")
    return value


def _extract_event_timestamp(payload: Mapping[str, Any]) -> dt.datetime:
    """Извлекает обязательное время события из occurred_at (Redis) или created_at (action_log)."""
    raw_dt = payload.get("occurred_at")
    if raw_dt is None:
        raw_dt = payload.get("created_at")
    if raw_dt is None:
        raise ValueError("Missing required field: occurred_at")
    return _normalize_datetime(raw_dt)


def _extract_metadata(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """Извлекает словарь метаданных события из payload (Redis) или metadata (action_log)."""
    raw_meta = payload.get("payload")
    if not isinstance(raw_meta, Mapping):
        raw_meta = payload.get("metadata")
    return raw_meta if isinstance(raw_meta, Mapping) else {}


class DwellTimeCalculator:
    """Калькулятор времени нахождения задач в колонках канбан-доски."""

    def __init__(self, repository: TaskDwellTimeRepository) -> None:
        """Инициализирует калькулятор репозиторием интервалов."""
        self._repository = repository

    async def handle_task_created(
        self,
        *,
        task_id: int,
        column_id: int,
        project_id: int,
        board_id: int,
        entered_at: dt.datetime | str | None = None,
        user_id: int | None = None,
    ) -> TaskDwellTimeModel:
        """Создаёт запись входа задачи в начальную колонку (left_at = NULL)."""
        normalized_entered = _normalize_datetime(entered_at)
        return await self._repository.open_interval(
            task_id=task_id,
            column_id=column_id,
            project_id=project_id,
            board_id=board_id,
            entered_at=normalized_entered,
            user_id=user_id,
        )

    async def handle_task_moved(
        self,
        *,
        task_id: int,
        old_column_id: int,
        new_column_id: int,
        project_id: int,
        board_id: int,
        moved_at: dt.datetime | str | None = None,
        user_id: int | None = None,
    ) -> tuple[TaskDwellTimeModel | None, TaskDwellTimeModel | None]:
        """Закрывает открытый интервал в old_column_id и открывает новый в new_column_id."""
        normalized_moved = _normalize_datetime(moved_at)
        if old_column_id == new_column_id:
            existing = await self._repository.get_open_interval(
                task_id=task_id,
                column_id=new_column_id,
            )
            return None, existing

        closed = await self._repository.close_interval(
            task_id=task_id,
            column_id=old_column_id,
            left_at=normalized_moved,
        )
        opened = await self._repository.open_interval(
            task_id=task_id,
            column_id=new_column_id,
            project_id=project_id,
            board_id=board_id,
            entered_at=normalized_moved,
            user_id=user_id,
        )
        return closed, opened

    async def handle_event(self, payload: Mapping[str, Any]) -> None:
        """Обрабатывает событие PHP-контракта (RedisEventPublisher / analytics_action_log)."""
        event_type = payload.get("event_type") or payload.get("action_type")
        if not isinstance(event_type, str) or not event_type:
            raise ValueError("Missing required field: event_type")
        if event_type not in (_EVENT_TASK_CREATED, _EVENT_TASK_MOVED):
            raise ValueError(f"Unsupported dwell_time event: {event_type}")

        entity_type = payload.get("entity_type")
        if entity_type != "Task":
            raise ValueError(f"Unsupported entity_type: {entity_type!r}")

        task_id = _require_int(payload, "entity_id")
        project_id = _require_int(payload, "project_id")
        board_id = _require_int(payload, "board_id")
        user_id = _parse_int(payload, "user_id")
        event_dt = _extract_event_timestamp(payload)
        metadata = _extract_metadata(payload)

        if event_type == _EVENT_TASK_CREATED:
            column_id = _require_int(metadata, "column_id")
            await self.handle_task_created(
                task_id=task_id,
                column_id=column_id,
                project_id=project_id,
                board_id=board_id,
                entered_at=event_dt,
                user_id=user_id,
            )
            return

        old_column_id = _require_int(metadata, "oldColumnId")
        new_column_id = _require_int(metadata, "newColumnId")
        if old_column_id == new_column_id:
            return
        await self.handle_task_moved(
            task_id=task_id,
            old_column_id=old_column_id,
            new_column_id=new_column_id,
            project_id=project_id,
            board_id=board_id,
            moved_at=event_dt,
            user_id=user_id,
        )

    async def calculate_by_task(
        self,
        task_id: int,
        *,
        period_start: dt.datetime | dt.date | None = None,
        period_end: dt.datetime | dt.date | None = None,
        final_column_ids: Collection[int] | None = None,
        column_names: Mapping[int, str] | None = None,
    ) -> list[ColumnDwellTimeDto]:
        """Рассчитывает время нахождения конкретной задачи по каждой колонке."""
        stats = await self._repository.get_average_by_column(
            task_id=task_id,
            period_start=_normalize_period_bound(period_start),
            period_end=_normalize_period_bound(period_end),
        )
        return self._build_report(
            stats,
            final_column_ids=final_column_ids,
            column_names=column_names,
        )

    async def calculate_by_board(
        self,
        board_id: int,
        *,
        period_start: dt.datetime | dt.date | None = None,
        period_end: dt.datetime | dt.date | None = None,
        final_column_ids: Collection[int] | None = None,
        column_names: Mapping[int, str] | None = None,
    ) -> list[ColumnDwellTimeDto]:
        """Рассчитывает среднее время задач по колонкам в разрезе доски."""
        stats = await self._repository.get_average_by_column(
            board_id=board_id,
            period_start=_normalize_period_bound(period_start),
            period_end=_normalize_period_bound(period_end),
        )
        return self._build_report(
            stats,
            final_column_ids=final_column_ids,
            column_names=column_names,
        )

    async def calculate_by_project(
        self,
        project_id: int,
        *,
        period_start: dt.datetime | dt.date | None = None,
        period_end: dt.datetime | dt.date | None = None,
        final_column_ids: Collection[int] | None = None,
        column_names: Mapping[int, str] | None = None,
    ) -> list[ColumnDwellTimeDto]:
        """Рассчитывает среднее время задач по колонкам в разрезе проекта."""
        stats = await self._repository.get_average_by_column(
            project_id=project_id,
            period_start=_normalize_period_bound(period_start),
            period_end=_normalize_period_bound(period_end),
        )
        return self._build_report(
            stats,
            final_column_ids=final_column_ids,
            column_names=column_names,
        )

    async def calculate_by_system(
        self,
        *,
        period_start: dt.datetime | dt.date | None = None,
        period_end: dt.datetime | dt.date | None = None,
        final_column_ids: Collection[int] | None = None,
        column_names: Mapping[int, str] | None = None,
    ) -> list[ColumnDwellTimeDto]:
        """Рассчитывает глобальное среднее время задач по колонкам по всей системе."""
        stats = await self._repository.get_average_by_column(
            period_start=_normalize_period_bound(period_start),
            period_end=_normalize_period_bound(period_end),
        )
        return self._build_report(
            stats,
            final_column_ids=final_column_ids,
            column_names=column_names,
        )

    @staticmethod
    def _build_report(
        stats: list[ColumnDwellStats],
        *,
        final_column_ids: Collection[int] | None = None,
        column_names: Mapping[int, str] | None = None,
    ) -> list[ColumnDwellTimeDto]:
        """Формирует список ColumnDwellTimeDto с учётом всех колонок из column_names и финальных."""
        final_ids = set(final_column_ids) if final_column_ids is not None else set()
        names = column_names or {}
        stats_by_column = {stat.column_id: stat for stat in stats}

        ordered_column_ids: list[int] = list(names.keys())
        for stat in stats:
            if stat.column_id not in names:
                ordered_column_ids.append(stat.column_id)

        items: list[ColumnDwellTimeDto] = []
        for column_id in ordered_column_ids:
            col_stat = stats_by_column.get(column_id)
            col_name = names.get(column_id, f"Column {column_id}")
            task_count = col_stat.task_count if col_stat is not None else 0

            if column_id in final_ids:
                items.append(
                    ColumnDwellTimeDto(
                        column_id=column_id,
                        column_name=col_name,
                        avg_dwell_seconds=None,
                        avg_dwell_human=format_dwell_human(None, is_final=True),
                        task_count=task_count,
                        total_dwell_seconds=None,
                    ),
                )
                continue

            if col_stat is None or col_stat.avg_dwell_seconds is None:
                avg_seconds = 0
                total_seconds = 0
            else:
                avg_seconds = int(round(col_stat.avg_dwell_seconds))
                total_seconds = (
                    col_stat.total_dwell_seconds if col_stat.total_dwell_seconds is not None else 0
                )

            items.append(
                ColumnDwellTimeDto(
                    column_id=column_id,
                    column_name=col_name,
                    avg_dwell_seconds=avg_seconds,
                    avg_dwell_human=format_dwell_human(avg_seconds, is_final=False),
                    task_count=task_count,
                    total_dwell_seconds=total_seconds,
                ),
            )

        return items
