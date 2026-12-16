from __future__ import annotations

import asyncio
import calendar
import datetime as dt
import hashlib
import logging
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from weakref import WeakKeyDictionary

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.infrastructure.db import ActionLogModel

logger = logging.getLogger(__name__)

# Служебные даты маркеров дедупликации и состояния задач в analytics_summary.
TASK_LOAD_DEDUP_DATE = dt.date(1970, 1, 1)
SUMMARY_DEDUP_DATE = dt.date(1970, 1, 2)
TASK_STATE_MARKER_DATE = dt.date(1970, 1, 3)
MARKER_DATES: tuple[dt.date, ...] = (
    TASK_LOAD_DEDUP_DATE,
    SUMMARY_DEDUP_DATE,
    TASK_STATE_MARKER_DATE,
)

SQL_CHUNK_SIZE = 500
LOCK_POLL_INTERVAL_SECONDS = 0.05

# Контракт сущностей и событий PHP-слушателей (Task/Project/CompanyAnalyticsListener).
ENTITY_TASK = "Task"
ENTITY_PROJECT = "Project"
ENTITY_BOARD = "Board"
ENTITY_COMPANY = "Company"

EVENT_TASK_CREATED = "TaskCreated"
EVENT_TASK_MOVED = "TaskMovedToColumn"
EVENT_TASK_ASSIGNED = "TaskAssigned"
EVENT_TASK_UPDATED = "TaskUpdated"
EVENT_TASK_DELETED = "TaskSoftDeleted"
EVENT_TASK_RESTORED = "TaskRestored"

EVENT_PROJECT_CREATED = "ProjectCreated"
EVENT_INVITATION_ACCEPTED = "InvitationAccepted"
EVENT_PROJECT_MEMBER_ADDED = "ProjectMemberAdded"
EVENT_PROJECT_MEMBER_REMOVED = "ProjectMemberRemoved"
EVENT_BOARD_CREATED = "BoardCreated"

EVENT_COMPANY_CREATED = "CompanyCreated"
EVENT_COMPANY_MEMBER_ADDED = "CompanyMemberAdded"
EVENT_COMPANY_MEMBER_REMOVED = "CompanyMemberRemoved"

DWELL_TIME_EVENTS: frozenset[str] = frozenset({EVENT_TASK_CREATED, EVENT_TASK_MOVED})

TASK_LOAD_EVENTS: frozenset[str] = frozenset(
    {
        EVENT_TASK_CREATED,
        EVENT_TASK_MOVED,
        EVENT_TASK_ASSIGNED,
        EVENT_TASK_UPDATED,
        EVENT_TASK_DELETED,
        EVENT_TASK_RESTORED,
        EVENT_PROJECT_CREATED,
        EVENT_INVITATION_ACCEPTED,
        EVENT_PROJECT_MEMBER_ADDED,
        EVENT_PROJECT_MEMBER_REMOVED,
        EVENT_BOARD_CREATED,
        EVENT_COMPANY_CREATED,
        EVENT_COMPANY_MEMBER_ADDED,
        EVENT_COMPANY_MEMBER_REMOVED,
    },
)

TASK_STATE_EVENTS: frozenset[str] = frozenset(
    {
        EVENT_TASK_MOVED,
        EVENT_TASK_ASSIGNED,
        EVENT_TASK_DELETED,
        EVENT_TASK_RESTORED,
    },
)

NON_NEGATIVE_SUMMARY_KEYS: frozenset[str] = frozenset(
    {
        "total_actions",
        "total_tasks",
        "active_tasks",
        "completed_tasks",
        "deleted_tasks",
        "task_lifetime_seconds_sum",
        "task_lifetime_tasks_count",
    },
)
SUMMARY_COUNTER_STATIC_KEYS: frozenset[str] = frozenset(
    {
        *NON_NEGATIVE_SUMMARY_KEYS,
        "conversion_rate",
        "avg_task_lifetime_seconds",
    },
)

STATIC_CACHE_PATTERNS: tuple[str, ...] = (
    "analytics:summary:*",
    "analytics:ktu:*",
    "analytics:dwell:*",
    "analytics:task_load:*",
    "analytics:cache:*",
)
PROJECT_CACHE_PATTERNS: tuple[str, ...] = (
    "analytics:ktu:*",
    "analytics:dwell:*",
    "analytics:task_load:*",
    "analytics:cache:*",
)

_IN_PROCESS_REBUILD_LOCKS: WeakKeyDictionary[
    asyncio.AbstractEventLoop,
    dict[tuple[str, str], asyncio.Lock],
] = WeakKeyDictionary()


class RebuildLockError(TimeoutError):
    """Выбрасывается, если блокировка пересчёта не получена за отведённый таймаут."""


class RebuildDataError(RuntimeError):
    """Выбрасывается, если исторические данные события невозможно достоверно восстановить."""


@dataclass(frozen=True)
class RebuildResult:
    """Результат выполнения полного или фильтрованного пересчёта аналитики."""

    status: str
    processed_events: int
    batches_processed: int
    skipped_events: int
    dwell_time_records: int
    task_load_records: int
    ktu_records: int
    summary_records: int
    cache_keys_invalidated: int
    project_id: int | None
    period_start: dt.date | None
    period_end: dt.date | None
    started_at: dt.datetime
    finished_at: dt.datetime


@dataclass
class TaskStateSnapshot:
    """Снимок жизненного цикла задачи для пред-/пост-периодной синхронизации."""

    exists: bool = False
    is_completed: bool = False
    is_deleted: bool = False
    assignee_id: int | None = None
    created_ts: int | None = None
    completed_ts: int | None = None
    lifetime_counted: bool = False
    lifetime_seconds: int = 0
    last_dt: dt.datetime | None = None


@dataclass(frozen=True)
class SummarySnapshotRow:
    """Сохранённая строка analytics_summary для восстановления после сверки дня."""

    scope_type: str
    scope_id: int
    metric_key: str
    metric_value: Decimal
    period_start: dt.date | None
    period_end: dt.date | None
    calculated_at: dt.datetime


@dataclass(frozen=True)
class FilteredScanInfo:
    """Метаданные затронутой области для фильтрованного пересчёта."""

    board_ids: set[int]
    company_ids: set[int]
    task_ids: set[int]
    dates: set[dt.date]
    user_ids: set[int]


def utc_now_naive() -> dt.datetime:
    """Возвращает текущее время UTC без tzinfo с точностью до секунд."""
    return dt.datetime.now(dt.UTC).replace(tzinfo=None, microsecond=0)


def dt_to_unix_ts(value: dt.datetime) -> int:
    """Конвертирует naive UTC datetime в Unix timestamp (секунды)."""
    return int(value.replace(tzinfo=dt.UTC).timestamp())


def parse_int(source: Mapping[str, Any], key: str, *, strict: bool = False) -> int | None:
    """Извлекает целое значение по точному ключу из словаря."""
    value = source.get(key)
    if value is None:
        return None
    if isinstance(value, bool):
        if strict:
            raise ValueError(f"Invalid integer field {key}={value!r}")
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return int(value.strip())
        except ValueError as exc:
            if strict:
                raise ValueError(f"Invalid integer field {key}={value!r}") from exc
            return None
    if strict:
        raise ValueError(f"Invalid integer field {key}={value!r}")
    return None


def parse_positive_int(
    source: Mapping[str, Any],
    key: str,
    *,
    strict: bool = False,
) -> int | None:
    """Извлекает положительный int по точному ключу (0 или None -> None)."""
    value = parse_int(source, key, strict=strict)
    return value if (value is not None and value > 0) else None


def extract_metadata_user_ids(row: ActionLogModel) -> set[int]:
    """Извлекает ID затронутых пользователей из PHP-записи analytics_action_log."""
    users: set[int] = set()
    if row.user_id > 0:
        users.add(row.user_id)
    if not isinstance(row.metadata_, Mapping):
        return users
    for key in ("assignedTo", "user_id"):
        uid = parse_positive_int(row.metadata_, key)
        if uid is not None:
            users.add(uid)
    return users


def is_summary_counter_key(metric_key: str) -> bool:
    """Определяет, относится ли ключ метрики к агрегируемым счётчикам сводки."""
    return metric_key in SUMMARY_COUNTER_STATIC_KEYS or metric_key.startswith("actions.")


def task_load_dedup_key(event_id: str) -> tuple[str, int]:
    """Возвращает ключ и бакет дедупликации события для TaskLoadCalculator."""
    digest = hashlib.sha256(event_id.encode("utf-8")).hexdigest()
    bucket_id = (int(digest[:8], 16) & 0x7FFFFFFF) or 1
    return f"task_load.event.{digest[:32]}", bucket_id


def summary_dedup_key(event_id: str) -> tuple[str, int]:
    """Возвращает ключ и бакет дедупликации события для SummaryCalculator."""
    digest = hashlib.sha256(event_id.encode("utf-8")).hexdigest()
    bucket_id = (int(digest[:8], 16) & 0x7FFFFFFF) or 1
    return f"summary.event.{digest[:32]}", bucket_id


def month_bounds(day: dt.date) -> tuple[dt.date, dt.date]:
    """Возвращает первый и последний дни календарного месяца для указанной даты."""
    last_day = calendar.monthrange(day.year, day.month)[1]
    return day.replace(day=1), day.replace(day=last_day)


def compute_conversion_rate(total_tasks: int, completed_tasks: int) -> Decimal:
    """Вычисляет процент завершённых задач в диапазоне [0.00, 100.00]."""
    if total_tasks <= 0 or completed_tasks <= 0:
        return Decimal("0.00")
    raw_rate = (Decimal(completed_tasks) / Decimal(total_tasks)) * Decimal("100")
    rate = min(max(raw_rate, Decimal("0")), Decimal("100"))
    return rate.quantize(Decimal("0.01"))


def action_log_to_payload(row: ActionLogModel) -> dict[str, Any]:
    """Преобразует ORM-запись `analytics_action_log` в словарь события PHP-контракта."""
    metadata = dict(row.metadata_) if isinstance(row.metadata_, Mapping) else {}
    payload: dict[str, Any] = {
        "event_id": f"action_log:{row.id}",
        "event_type": row.action_type,
        "action_type": row.action_type,
        "entity_type": row.entity_type,
        "entity_id": row.entity_id,
        "user_id": row.user_id,
        "project_id": row.project_id,
        "board_id": row.board_id,
        "company_id": row.company_id,
        "created_at": row.created_at,
        "occurred_at": row.created_at,
        "metadata": metadata,
    }
    if row.entity_type == ENTITY_TASK:
        payload["task_id"] = row.entity_id
    elif row.entity_type == ENTITY_PROJECT and payload["project_id"] is None:
        payload["project_id"] = row.entity_id
    elif row.entity_type == ENTITY_BOARD and payload["board_id"] is None:
        payload["board_id"] = row.entity_id
    elif row.entity_type == ENTITY_COMPANY and payload["company_id"] is None:
        payload["company_id"] = row.entity_id
    return payload


def _get_in_process_rebuild_lock(db_engine: AsyncEngine, lock_name: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    loop_locks = _IN_PROCESS_REBUILD_LOCKS.setdefault(loop, {})
    key = (str(db_engine.url), lock_name)
    lock = loop_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        loop_locks[key] = lock
    return lock


@asynccontextmanager
async def rebuild_advisory_lock(
    db_engine: AsyncEngine,
    *,
    timeout_seconds: float,
) -> AsyncIterator[None]:
    """Захватывает локальную и MySQL advisory-блокировку `rb:global` для пересчёта."""
    lock_name = "rb:global"
    deadline = time.monotonic() + timeout_seconds
    local_lock = _get_in_process_rebuild_lock(db_engine, lock_name)

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise RebuildLockError(f"Could not acquire rebuild advisory lock: {lock_name}")
    try:
        await asyncio.wait_for(local_lock.acquire(), timeout=remaining)
    except TimeoutError as exc:
        raise RebuildLockError(
            f"Could not acquire rebuild advisory lock: {lock_name}",
        ) from exc

    try:
        while True:
            async with db_engine.connect() as lock_conn:
                ac_conn = await lock_conn.execution_options(isolation_level="AUTOCOMMIT")
                acquired: Any = (
                    await ac_conn.execute(
                        text("SELECT GET_LOCK(:name, 0)"),
                        {"name": lock_name},
                    )
                ).scalar_one()
                if acquired == 1:
                    try:
                        yield
                    finally:
                        released = False
                        try:
                            await ac_conn.execute(
                                text("SELECT RELEASE_LOCK(:name)"),
                                {"name": lock_name},
                            )
                            released = True
                        except (SQLAlchemyError, OSError):
                            logger.warning(
                                "Failed to release advisory lock '%s' cleanly",
                                lock_name,
                            )
                        if not released:
                            try:
                                await lock_conn.invalidate()
                            except (SQLAlchemyError, OSError):
                                logger.warning(
                                    "Failed to invalidate connection for advisory lock '%s'",
                                    lock_name,
                                )
                    return

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RebuildLockError(
                    f"Could not acquire rebuild advisory lock: {lock_name}",
                )
            await asyncio.sleep(min(LOCK_POLL_INTERVAL_SECONDS, remaining))
    finally:
        local_lock.release()
