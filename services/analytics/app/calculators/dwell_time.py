import datetime as dt
import json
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

_CREATED_EVENTS: frozenset[str] = frozenset(
    {"TaskCreated", "TaskCreatedEvent", "task.created", "task_created"},
)
_MOVED_EVENTS: frozenset[str] = frozenset(
    {"TaskMovedToColumn", "TaskMovedToColumnEvent", "task.moved", "task_moved"},
)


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


def _normalize_datetime(value: dt.datetime | str | int | float | None) -> dt.datetime:
    """Приводит дату/время события к naive UTC с точностью до секунд."""
    if value is None:
        return dt.datetime.now(dt.UTC).replace(tzinfo=None, microsecond=0)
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


def _extract_int_from_mapping(source: Mapping[str, Any], *keys: str) -> int | None:
    """Извлекает целое число по первому найденному ключу из одного словаря."""
    for key in keys:
        value = source.get(key)
        if value is None or isinstance(value, bool):
            continue
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.strip():
            try:
                return int(value.strip())
            except ValueError as exc:
                raise ValueError(f"Invalid integer field {key}={value!r}") from exc
    return None


def _extract_int(
    payload: Mapping[str, Any],
    *keys: str,
    metadata: Mapping[str, Any] | None = None,
) -> int | None:
    """Извлекает целое число по приоритету ключей из payload с fallback на metadata."""
    sources: tuple[Mapping[str, Any], ...] = (
        (payload, metadata) if metadata is not None else (payload,)
    )
    for key in keys:
        for source in sources:
            value = _extract_int_from_mapping(source, key)
            if value is not None:
                return value
    return None


def _require_int(
    payload: Mapping[str, Any],
    field_label: str,
    *keys: str,
    metadata: Mapping[str, Any] | None = None,
) -> int:
    """Извлекает обязательное целое поле из payload/metadata или бросает ValueError."""
    value = _extract_int(payload, *keys, metadata=metadata)
    if value is None:
        raise ValueError(f"Missing required field: {field_label}")
    return value


def _extract_event_timestamp(
    payload: Mapping[str, Any],
    *,
    metadata: Mapping[str, Any] | None = None,
) -> dt.datetime:
    """Извлекает и нормализует метку времени события из payload или metadata."""
    timestamp_keys = (
        "occurred_at",
        "occurredAt",
        "moved_at",
        "movedAt",
        "created_at",
        "createdAt",
        "timestamp",
        "event_time",
    )
    sources: tuple[Mapping[str, Any], ...] = (
        (payload, metadata) if metadata is not None else (payload,)
    )
    for key in timestamp_keys:
        for source in sources:
            if source.get(key) is not None:
                return _normalize_datetime(source[key])
    return _normalize_datetime(None)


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
        entered_at: dt.datetime | str | int | float | None = None,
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
        moved_at: dt.datetime | str | int | float | None = None,
        user_id: int | None = None,
    ) -> tuple[TaskDwellTimeModel | None, TaskDwellTimeModel]:
        """Закрывает открытый интервал в old_column_id и открывает новый в new_column_id."""
        normalized_moved = _normalize_datetime(moved_at)
        if old_column_id == new_column_id:
            current = await self._repository.open_interval(
                task_id=task_id,
                column_id=new_column_id,
                project_id=project_id,
                board_id=board_id,
                entered_at=normalized_moved,
                user_id=user_id,
            )
            return None, current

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
        """Маршрутизирует сырой словарь события (Redis/EventProcessor/analytics_action_log)."""
        raw_event = payload.get("event_type") or payload.get("action_type") or payload.get("event")
        if not isinstance(raw_event, str) or not raw_event:
            raise ValueError("Missing required field: event_type")

        metadata: dict[str, Any] = {}
        for meta_key in ("payload", "metadata"):
            raw_meta = payload.get(meta_key)
            if isinstance(raw_meta, Mapping):
                metadata.update(raw_meta)
            elif isinstance(raw_meta, str) and raw_meta.strip():
                try:
                    decoded_meta = json.loads(raw_meta)
                except json.JSONDecodeError:
                    decoded_meta = None
                if isinstance(decoded_meta, Mapping):
                    metadata.update(decoded_meta)

        entity_type = payload.get("entity_type") or payload.get("entityType")
        is_task_entity = entity_type is None or (
            isinstance(entity_type, str) and entity_type.strip().lower() == "task"
        )
        task_keys: tuple[str, ...] = (
            ("task_id", "taskId", "entity_id", "entityId")
            if is_task_entity
            else ("task_id", "taskId")
        )

        task_id = _require_int(payload, "task_id", *task_keys, metadata=metadata)
        project_id = _require_int(
            payload,
            "project_id",
            "project_id",
            "projectId",
            metadata=metadata,
        )
        board_id = _require_int(
            payload,
            "board_id",
            "board_id",
            "boardId",
            metadata=metadata,
        )
        event_dt = _extract_event_timestamp(payload, metadata=metadata)

        if raw_event in _CREATED_EVENTS:
            column_id = _require_int(
                payload,
                "column_id",
                "column_id",
                "columnId",
                metadata=metadata,
            )
            user_id = _extract_int(
                payload,
                "created_by",
                "createdBy",
                "user_id",
                "userId",
                metadata=metadata,
            )
            await self.handle_task_created(
                task_id=task_id,
                column_id=column_id,
                project_id=project_id,
                board_id=board_id,
                entered_at=event_dt,
                user_id=user_id,
            )
            return

        if raw_event in _MOVED_EVENTS:
            old_column_id = _require_int(
                payload,
                "old_column_id",
                "old_column_id",
                "oldColumnId",
                "from_column_id",
                "fromColumnId",
                metadata=metadata,
            )
            new_column_id = _require_int(
                payload,
                "new_column_id",
                "new_column_id",
                "newColumnId",
                "to_column_id",
                "toColumnId",
                "column_id",
                "columnId",
                metadata=metadata,
            )
            user_id = _extract_int(
                payload,
                "moved_by",
                "movedBy",
                "user_id",
                "userId",
                metadata=metadata,
            )
            await self.handle_task_moved(
                task_id=task_id,
                old_column_id=old_column_id,
                new_column_id=new_column_id,
                project_id=project_id,
                board_id=board_id,
                moved_at=event_dt,
                user_id=user_id,
            )
            return

        raise ValueError(f"Unsupported dwell_time event: {raw_event}")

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
        """Формирует список ColumnDwellTimeDto с учётом финальных колонок и форматирования."""
        final_ids = set(final_column_ids) if final_column_ids is not None else set()
        names = column_names or {}
        items: list[ColumnDwellTimeDto] = []

        for stat in stats:
            col_name = names.get(stat.column_id, f"Column {stat.column_id}")
            if stat.column_id in final_ids:
                items.append(
                    ColumnDwellTimeDto(
                        column_id=stat.column_id,
                        column_name=col_name,
                        avg_dwell_seconds=None,
                        avg_dwell_human=format_dwell_human(None, is_final=True),
                        task_count=stat.task_count,
                        total_dwell_seconds=None,
                    ),
                )
                continue

            if stat.avg_dwell_seconds is None:
                avg_seconds = 0
                total_seconds = 0
            else:
                avg_seconds = int(round(stat.avg_dwell_seconds))
                total_seconds = (
                    stat.total_dwell_seconds if stat.total_dwell_seconds is not None else 0
                )

            items.append(
                ColumnDwellTimeDto(
                    column_id=stat.column_id,
                    column_name=col_name,
                    avg_dwell_seconds=avg_seconds,
                    avg_dwell_human=format_dwell_human(avg_seconds, is_final=False),
                    task_count=stat.task_count,
                    total_dwell_seconds=total_seconds,
                ),
            )

        return items
