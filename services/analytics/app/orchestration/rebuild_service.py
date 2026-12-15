from __future__ import annotations

import asyncio
import calendar
import datetime as dt
import hashlib
import logging
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, cast
from weakref import WeakKeyDictionary

from redis.exceptions import RedisError
from sqlalchemy import ColumnElement, and_, delete, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.calculators.dwell_time import DwellTimeCalculator
from app.calculators.ktu import KtuCalculator, resolve_ktu_period
from app.calculators.summary import SummaryCalculator
from app.calculators.task_load import TaskLoadCalculator
from app.infrastructure.db import (
    ActionLogModel,
    AnalyticsSummaryModel,
    KtuRecordModel,
    TaskDwellTimeModel,
    UserTaskLoadModel,
)
from app.infrastructure.php_client import PHPClient, PHPClientError
from app.infrastructure.redis_client import RedisClient, RedisUnavailableError
from app.infrastructure.repositories import (
    ActionLogRepository,
    AnalyticsSummaryRepository,
    KtuRepository,
    ScopeType,
    TaskDwellTimeRepository,
    UserTaskLoadRepository,
)

__all__ = [
    "RebuildLockError",
    "RebuildResult",
    "RebuildService",
    "action_log_to_payload",
]

logger = logging.getLogger(__name__)

_TASK_LOAD_DEDUP_DATE = dt.date(1970, 1, 1)
_SUMMARY_DEDUP_DATE = dt.date(1970, 1, 2)
_TASK_STATE_MARKER_DATE = dt.date(1970, 1, 3)
_MARKER_DATES: tuple[dt.date, ...] = (
    _TASK_LOAD_DEDUP_DATE,
    _SUMMARY_DEDUP_DATE,
    _TASK_STATE_MARKER_DATE,
)
_SQL_CHUNK_SIZE = 500
_SYNTHETIC_FINAL_COLUMN_ID = 0

_DWELL_CREATED_EVENTS: frozenset[str] = frozenset(
    {"TaskCreated", "TaskCreatedEvent", "task.created", "task_created"},
)
_DWELL_MOVED_EVENTS: frozenset[str] = frozenset(
    {"TaskMovedToColumn", "TaskMovedToColumnEvent", "task.moved", "task_moved"},
)
_DWELL_COMPLETED_EVENTS: frozenset[str] = frozenset(
    {"TaskCompletedEvent", "task.completed", "task_completed"},
)
_TASK_REOPENED_EVENTS: frozenset[str] = frozenset(
    {"TaskReopenedEvent", "task.reopened", "task_reopened"},
)
_TASK_DELETED_EVENTS: frozenset[str] = frozenset(
    {
        "TaskSoftDeleted",
        "TaskDeletedEvent",
        "TaskSoftDeletedEvent",
        "task.deleted",
        "task_deleted",
        "task_soft_deleted",
    },
)
_TASK_RESTORED_EVENTS: frozenset[str] = frozenset(
    {"TaskRestored", "TaskRestoredEvent", "task.restored", "task_restored"},
)
_TASK_ASSIGNED_EVENTS: frozenset[str] = frozenset(
    {
        "TaskAssigned",
        "TaskAssignedEvent",
        "TaskReassignedEvent",
        "task.assigned",
        "task_assigned",
        "task.reassigned",
        "task_reassigned",
        "task_assignee_changed",
    },
)
_TASK_UPDATED_EVENTS: frozenset[str] = frozenset(
    {"TaskUpdated", "TaskUpdatedEvent", "task.updated", "task_updated"},
)
_STICKER_ATTACHED_EVENTS: frozenset[str] = frozenset(
    {
        "StickerAttachedToTask",
        "StickerAttachedToTaskEvent",
        "sticker.attached",
        "sticker_attached",
        "task.sticker_attached",
    },
)
_TASK_LOAD_SUPPORTED_EVENTS: frozenset[str] = frozenset(
    {
        *_DWELL_CREATED_EVENTS,
        *_DWELL_MOVED_EVENTS,
        *_DWELL_COMPLETED_EVENTS,
        *_TASK_REOPENED_EVENTS,
        *_TASK_DELETED_EVENTS,
        *_TASK_RESTORED_EVENTS,
        *_TASK_ASSIGNED_EVENTS,
        *_TASK_UPDATED_EVENTS,
        "ProjectMemberAdded",
        "ProjectMemberAddedEvent",
        "project.member_added",
        "project.member.added",
        "project_member_added",
        "ProjectMemberRemoved",
        "ProjectMemberRemovedEvent",
        "project.member_removed",
        "project.member.removed",
        "project_member_removed",
        "CompanyMemberAdded",
        "CompanyMemberAddedEvent",
        "CompanyMemberRoleUpdatedEvent",
        "company.member_added",
        "company.member.added",
        "company_member_added",
        "company.member_role_updated",
        "company.member.role_updated",
        "company_member_role_updated",
        "CompanyMemberRemoved",
        "CompanyMemberRemovedEvent",
        "company.member_removed",
        "company.member.removed",
        "company_member_removed",
    },
)
_PHP_TO_LEGACY_EVENT_NAME: Mapping[str, str] = {
    "TaskCreated": "task.created",
    "TaskMovedToColumn": "task.moved",
    "TaskSoftDeleted": "task.deleted",
    "TaskRestored": "task.restored",
    "TaskAssigned": "task.assigned",
    "TaskUpdated": "task.updated",
    "ProjectMemberAdded": "project.member_added",
    "ProjectMemberRemoved": "project.member_removed",
    "CompanyMemberAdded": "company.member_added",
    "CompanyMemberRemoved": "company.member_removed",
}
_PHP_PROJECT_MEMBERSHIP_EVENTS: frozenset[str] = frozenset(
    {"ProjectMemberAdded", "ProjectMemberRemoved"},
)

_NON_NEGATIVE_SUMMARY_KEYS: frozenset[str] = frozenset(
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
_SUMMARY_COUNTER_STATIC_KEYS: frozenset[str] = frozenset(
    {
        *_NON_NEGATIVE_SUMMARY_KEYS,
        "conversion_rate",
        "avg_task_lifetime_seconds",
    },
)
_STATIC_CACHE_PATTERNS: tuple[str, ...] = (
    "analytics:summary:*",
    "analytics:ktu:*",
    "analytics:dwell:*",
    "analytics:task_load:*",
    "analytics:cache:*",
)
_PROJECT_CACHE_PATTERNS: tuple[str, ...] = (
    "analytics:ktu:*",
    "analytics:dwell:*",
    "analytics:task_load:*",
    "analytics:cache:*",
)
_AFFECTED_USER_KEYS: tuple[str, ...] = (
    "user_id",
    "userId",
    "assignee_id",
    "assigneeId",
    "assigned_to",
    "assignedTo",
    "old_assignee_id",
    "oldAssigneeId",
    "previous_assignee_id",
    "previousAssigneeId",
    "new_assignee_id",
    "newAssigneeId",
    "executor_id",
    "executorId",
    "old_executor_id",
    "oldExecutorId",
    "new_executor_id",
    "newExecutorId",
    "old_user_id",
    "oldUserId",
    "member_user_id",
    "memberUserId",
    "target_user_id",
    "targetUserId",
    "author_id",
    "authorId",
    "created_by",
    "createdBy",
    "moved_by",
    "movedBy",
)
_LOCK_POLL_INTERVAL_SECONDS = 0.05
_IN_PROCESS_REBUILD_LOCKS: WeakKeyDictionary[
    asyncio.AbstractEventLoop,
    dict[tuple[str, str], asyncio.Lock],
] = WeakKeyDictionary()


class RebuildLockError(TimeoutError):
    """Выбрасывается, если блокировка пересчёта не получена за отведённый таймаут."""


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
class _TrackedKtuTask:
    task_id: int
    project_id: int
    assignee_id: int | None = None
    column_id: int | None = None
    is_completed: bool = False
    is_deleted: bool = False
    story_points: Any = None
    complexity: Any = None
    difficulty: Any = None
    stickers: list[dict[str, Any]] = field(default_factory=list)
    created_at: dt.datetime | None = None
    completed_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None

    def to_ktu_dict(
        self,
        *,
        known_final_column_ids: set[int] | None = None,
    ) -> dict[str, Any]:
        """Формирует задачу в контракте TaskDto + StickerDto для KtuCalculator."""
        final_ids = known_final_column_ids or set()
        effective_column_id = self.column_id
        if self.is_completed and (
            effective_column_id is None or effective_column_id not in final_ids
        ):
            effective_column_id = _SYNTHETIC_FINAL_COLUMN_ID

        stickers: list[dict[str, Any]] = [dict(s) for s in self.stickers]
        existing_sticker_names = {
            name.strip().lower()
            for s in stickers
            if isinstance(name := s.get("name"), str) and name.strip()
        }
        if self.story_points is not None and "sp" not in existing_sticker_names:
            stickers.append({"name": "SP", "data": {"value": self.story_points}})
        if self.complexity is not None and "complexity" not in existing_sticker_names:
            stickers.append({"name": "complexity", "data": {"value": self.complexity}})
        if self.difficulty is not None and "difficulty" not in existing_sticker_names:
            stickers.append({"name": "difficulty", "data": {"value": self.difficulty}})

        return {
            "id": self.task_id,
            "projectId": self.project_id,
            "assignedTo": self.assignee_id,
            "columnId": effective_column_id,
            "deletedAt": self.updated_at.isoformat()
            if self.is_deleted and self.updated_at
            else ("deleted" if self.is_deleted else None),
            "createdAt": self.created_at,
            "completedAt": self.completed_at,
            "updatedAt": self.updated_at,
            "stickers": stickers,
        }


@dataclass
class _PrePeriodTaskState:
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
class _SummarySnapshotRow:
    scope_type: str
    scope_id: int
    metric_key: str
    metric_value: Decimal
    period_start: dt.date | None
    period_end: dt.date | None
    calculated_at: dt.datetime


@dataclass(frozen=True)
class _FilteredScanInfo:
    board_ids: set[int]
    company_ids: set[int]
    task_ids: set[int]
    dates: set[dt.date]
    user_ids: set[int]


@dataclass
class _ProjectlessTaskState:
    exists: bool = False
    assignee_id: int | None = None
    is_completed: bool = False
    is_deleted: bool = False


def _utc_now_naive() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None, microsecond=0)


def _dt_to_unix_ts(value: dt.datetime) -> int:
    return int(value.replace(tzinfo=dt.UTC).timestamp())


def _extract_int(
    payload: Mapping[str, Any],
    *keys: str,
    metadata: Mapping[str, Any] | None = None,
) -> int | None:
    sources: tuple[Mapping[str, Any], ...] = (
        (payload, metadata) if metadata is not None else (payload,)
    )
    for key in keys:
        for source in sources:
            value = source.get(key)
            if value is None or isinstance(value, bool):
                continue
            if isinstance(value, int):
                return value
            if isinstance(value, str) and value.strip():
                try:
                    return int(value.strip())
                except ValueError:
                    continue
    return None


def _extract_strict_int(
    payload: Mapping[str, Any],
    *keys: str,
    metadata: Mapping[str, Any] | None = None,
) -> int | None:
    sources: tuple[Mapping[str, Any], ...] = (
        (payload, metadata) if metadata is not None else (payload,)
    )
    for key in keys:
        for source in sources:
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


def _extract_bool(
    payload: Mapping[str, Any],
    *keys: str,
    metadata: Mapping[str, Any] | None = None,
) -> bool | None:
    sources: tuple[Mapping[str, Any], ...] = (
        (payload, metadata) if metadata is not None else (payload,)
    )
    for key in keys:
        for source in sources:
            value = source.get(key)
            if value is None:
                continue
            if isinstance(value, bool):
                return value
            if isinstance(value, int):
                return value != 0
            if isinstance(value, str):
                lowered = value.strip().lower()
                if lowered in {"true", "1", "yes", "on"}:
                    return True
                if lowered in {"false", "0", "no", "off"}:
                    return False
    return None


def _is_summary_counter_key(metric_key: str) -> bool:
    return metric_key in _SUMMARY_COUNTER_STATIC_KEYS or metric_key.startswith("actions.")


def _task_load_dedup_key(event_id: str) -> tuple[str, int]:
    digest = hashlib.sha256(event_id.encode("utf-8")).hexdigest()
    bucket_id = int(digest[:8], 16) & 0x7FFFFFFF
    return f"task_load.event.{digest[:32]}", bucket_id


def _summary_dedup_key(event_id: str) -> tuple[str, int]:
    digest = hashlib.sha256(event_id.encode("utf-8")).hexdigest()
    bucket_id = (int(digest[:8], 16) & 0x7FFFFFFF) or 1
    return f"summary.event.{digest[:32]}", bucket_id


def _month_bounds(day: dt.date) -> tuple[dt.date, dt.date]:
    last_day = calendar.monthrange(day.year, day.month)[1]
    return day.replace(day=1), day.replace(day=last_day)


def _compute_conversion_rate(total_tasks: int, completed_tasks: int) -> Decimal:
    if total_tasks <= 0 or completed_tasks <= 0:
        return Decimal("0.00")
    raw_rate = (Decimal(completed_tasks) / Decimal(total_tasks)) * Decimal("100")
    rate = min(max(raw_rate, Decimal("0")), Decimal("100"))
    return rate.quantize(Decimal("0.01"))


def _adapt_payload_for_legacy_calculators(
    payload: Mapping[str, Any],
    *,
    action_type: str,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Временный адаптер PHP-имён событий для task_load.py и summary.py до их обновления."""
    adapted = dict(payload)
    mapped_event = _PHP_TO_LEGACY_EVENT_NAME.get(action_type)
    if mapped_event is not None:
        adapted["event_type"] = mapped_event
        adapted["action_type"] = mapped_event
    if action_type in _PHP_PROJECT_MEMBERSHIP_EVENTS and metadata is not None:
        if not any(
            k in adapted or k in metadata
            for k in ("member_user_id", "memberUserId", "target_user_id", "targetUserId")
        ):
            member_uid = _extract_int(metadata, "user_id", "userId")
            if member_uid is not None:
                adapted["member_user_id"] = member_uid
    return adapted


def action_log_to_payload(row: ActionLogModel) -> dict[str, Any]:
    """Преобразует ORM-запись `analytics_action_log` в словарь события для калькуляторов."""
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
    entity_lower = row.entity_type.strip().lower()
    if entity_lower == "task":
        payload["task_id"] = row.entity_id
    elif entity_lower == "project" and payload["project_id"] is None:
        payload["project_id"] = row.entity_id
    elif entity_lower == "board" and payload["board_id"] is None:
        payload["board_id"] = row.entity_id
    elif entity_lower == "company" and payload["company_id"] is None:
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
async def _rebuild_advisory_lock(
    db_engine: AsyncEngine,
    *,
    timeout_seconds: float,
) -> AsyncIterator[None]:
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
                        finally:
                            if not released:
                                await lock_conn.invalidate()
                    return
                if acquired is None:
                    raise RebuildLockError(
                        f"MySQL failed while acquiring rebuild advisory lock: {lock_name}",
                    )

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RebuildLockError(
                    f"Could not acquire rebuild advisory lock: {lock_name}",
                )
            await asyncio.sleep(min(_LOCK_POLL_INTERVAL_SECONDS, remaining))
    finally:
        local_lock.release()


class RebuildService:
    """Сервис полного или фильтрованного идемпотентного пересчёта аналитики."""

    def __init__(
        self,
        db_engine: AsyncEngine,
        *,
        redis_client: RedisClient | None = None,
        php_client: PHPClient | None = None,
        batch_size: int = 500,
        lock_timeout_seconds: float = 60,
    ) -> None:
        """Инициализирует сервис пулом MySQL и опциональными клиентами Redis и PHP."""
        if batch_size < 1:
            raise ValueError("batch_size must be >= 1")
        if lock_timeout_seconds <= 0:
            raise ValueError("lock_timeout_seconds must be > 0")
        self._db_engine = db_engine
        self._session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            bind=db_engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        self._redis_client = redis_client
        self._php_client = php_client
        self._batch_size = batch_size
        self._lock_timeout_seconds = lock_timeout_seconds

    async def rebuild(
        self,
        *,
        project_id: int | None = None,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
        batch_size: int | None = None,
        token: str | None = None,
    ) -> RebuildResult:
        """Выполняет идемпотентный пересчёт производных таблиц по `analytics_action_log`."""
        effective_batch_size = self._batch_size if batch_size is None else batch_size
        if effective_batch_size < 1:
            raise ValueError("batch_size must be >= 1")
        if project_id is not None and project_id < 1:
            raise ValueError("project_id must be >= 1")
        if period_start is not None and period_end is not None and period_start > period_end:
            raise ValueError("period_start cannot be greater than period_end")

        started_at = _utc_now_naive()
        is_full_rebuild = project_id is None and period_start is None and period_end is None

        affected_boards: set[int] = set()
        affected_users: set[int] = set()
        affected_companies: set[int] = set()
        affected_load_users: set[int] = set()
        affected_summary_scopes: set[tuple[ScopeType, int]] = set()
        affected_dates: set[dt.date] = set()

        processed_events = 0
        batches_processed = 0
        skipped_events = 0

        async with _rebuild_advisory_lock(
            self._db_engine,
            timeout_seconds=self._lock_timeout_seconds,
        ):
            async with self._session_factory() as session:
                async with session.begin():
                    tracked_tasks: dict[tuple[int, int], _TrackedKtuTask] = {}
                    final_columns_cache: dict[tuple[str, int], frozenset[int]] = {}
                    project_final_columns: dict[int, set[int]] = {}
                    scan_info: _FilteredScanInfo | None = None

                    if is_full_rebuild:
                        await self._clear_all_derived_tables(session)
                    else:
                        scan_info = await self._scan_filtered_scope(
                            session,
                            project_id=project_id,
                            period_start=period_start,
                            period_end=period_end,
                            batch_size=effective_batch_size,
                        )
                        affected_boards.update(scan_info.board_ids)
                        affected_companies.update(scan_info.company_ids)
                        affected_dates.update(scan_info.dates)
                        affected_load_users.update(scan_info.user_ids)
                        affected_users.update(scan_info.user_ids)

                        cleared_scopes = await self._clear_filtered_derived_tables(
                            session,
                            project_id=project_id,
                            board_ids=scan_info.board_ids,
                            affected_dates=scan_info.dates,
                            period_start=period_start,
                            period_end=period_end,
                        )
                        affected_summary_scopes.update(cleared_scopes)

                        if period_start is not None and scan_info.task_ids:
                            await self._restore_pre_period_task_states(
                                session,
                                task_ids=scan_info.task_ids,
                                period_start=period_start,
                                final_columns_cache=final_columns_cache,
                                project_final_columns=project_final_columns,
                                tracked_tasks=tracked_tasks,
                                token=token,
                                batch_size=effective_batch_size,
                            )

                    dwell_repo = TaskDwellTimeRepository(session, auto_commit=False)
                    dwell_calc = DwellTimeCalculator(dwell_repo)
                    task_load_repo = UserTaskLoadRepository(session)
                    summary_repo = AnalyticsSummaryRepository(session)
                    action_repo = ActionLogRepository(session)
                    ktu_repo = KtuRepository(session)

                    task_load_calc = TaskLoadCalculator(
                        repository=task_load_repo,
                        summary_repository=summary_repo,
                        php_client=self._php_client,
                    )
                    summary_calc = SummaryCalculator(
                        summary_repository=summary_repo,
                        action_log_repository=action_repo,
                        dwell_time_repository=dwell_repo,
                        task_load_repository=task_load_repo,
                        ktu_repository=ktu_repo,
                        php_client=None,
                        redis_client=None,
                    )
                    ktu_calc = KtuCalculator(
                        repository=ktu_repo,
                        php_client=self._php_client,
                    )

                    discovered_project_periods: dict[
                        tuple[int, dt.date, dt.date],
                        dt.datetime,
                    ] = {}
                    discovered_projects: set[int] = set()
                    if project_id is not None:
                        discovered_projects.add(project_id)

                    last_created_at: dt.datetime | None = None
                    last_id: int | None = None

                    while True:
                        batch = await self._fetch_action_batch(
                            session,
                            project_id=project_id,
                            period_start=period_start,
                            period_end=period_end,
                            last_created_at=last_created_at,
                            last_id=last_id,
                            batch_size=effective_batch_size,
                        )
                        if not batch:
                            break

                        batches_processed += 1
                        for row in batch:
                            payload = action_log_to_payload(row)
                            ok = await self._replay_single_event(
                                session=session,
                                payload=payload,
                                row=row,
                                dwell_repo=dwell_repo,
                                dwell_calc=dwell_calc,
                                task_load_calc=task_load_calc,
                                summary_calc=summary_calc,
                                final_columns_cache=final_columns_cache,
                                project_final_columns=project_final_columns,
                                tracked_tasks=tracked_tasks,
                                discovered_projects=discovered_projects,
                                discovered_project_periods=discovered_project_periods,
                                affected_boards=affected_boards,
                                affected_companies=affected_companies,
                                affected_users=affected_users,
                                affected_load_users=affected_load_users,
                                affected_summary_scopes=affected_summary_scopes,
                                affected_dates=affected_dates,
                                token=token,
                            )
                            if ok:
                                processed_events += 1
                            else:
                                skipped_events += 1

                        last_row = batch[-1]
                        last_created_at = last_row.created_at
                        last_id = last_row.id

                    if period_end is not None:
                        await self._close_post_period_dwell_intervals(
                            session,
                            project_id=project_id,
                            period_start=period_start,
                            period_end=period_end,
                            dwell_repo=dwell_repo,
                            batch_size=effective_batch_size,
                        )
                        if scan_info is not None and scan_info.task_ids:
                            await self._fast_forward_post_period_task_states(
                                session,
                                task_ids=scan_info.task_ids,
                                period_end=period_end,
                                final_columns_cache=final_columns_cache,
                                project_final_columns=project_final_columns,
                                token=token,
                                batch_size=effective_batch_size,
                            )

                    if project_id is not None:
                        await self._recompute_user_total_load_slices(
                            session,
                            task_load_repo=task_load_repo,
                            user_ids=affected_load_users,
                            final_columns_cache=final_columns_cache,
                            project_final_columns=project_final_columns,
                            batch_size=effective_batch_size,
                            token=token,
                        )
                        await self._reconcile_cross_project_summaries_on_dates(
                            session,
                            project_id=project_id,
                            project_boards=affected_boards,
                            dates=affected_dates,
                            summary_calc=summary_calc,
                            final_columns_cache=final_columns_cache,
                            project_final_columns=project_final_columns,
                            affected_summary_scopes=affected_summary_scopes,
                            batch_size=effective_batch_size,
                            token=token,
                        )
                        await self._refresh_existing_all_time_summaries(
                            session,
                            summary_repo=summary_repo,
                            scopes=affected_summary_scopes,
                            calculated_at=started_at,
                        )
                    elif period_start is not None or period_end is not None:
                        await self._refresh_existing_all_time_summaries(
                            session,
                            summary_repo=summary_repo,
                            scopes=affected_summary_scopes,
                            calculated_at=started_at,
                        )

                    await self._recalculate_ktu(
                        session=session,
                        ktu_calc=ktu_calc,
                        discovered_project_periods=discovered_project_periods,
                        discovered_projects=discovered_projects,
                        tracked_tasks=tracked_tasks,
                        final_columns_cache=final_columns_cache,
                        project_final_columns=project_final_columns,
                        period_start=period_start,
                        period_end=period_end,
                        batch_size=effective_batch_size,
                        token=token,
                        fallback_calc_dt=started_at,
                    )

                    (
                        dwell_count,
                        task_load_count,
                        ktu_count,
                        summary_count,
                    ) = await self._count_derived_records(
                        session,
                        project_id=project_id,
                        board_ids=affected_boards,
                        period_start=period_start,
                        period_end=period_end,
                    )

        affected_users.update(affected_load_users)
        for scope_type, scope_id in affected_summary_scopes:
            if scope_type == "user":
                affected_users.add(scope_id)
            elif scope_type == "company":
                affected_companies.add(scope_id)
            elif scope_type == "board":
                affected_boards.add(scope_id)

        invalidated_keys = await self._invalidate_redis_cache(
            is_full_rebuild=is_full_rebuild,
            project_id=project_id,
            board_ids=affected_boards,
            user_ids=affected_users,
            company_ids=affected_companies,
        )

        finished_at = _utc_now_naive()
        logger.info(
            "Analytics rebuild completed: events=%d batches=%d skipped=%d "
            "dwell=%d task_load=%d ktu=%d summary=%d cache_invalidated=%d",
            processed_events,
            batches_processed,
            skipped_events,
            dwell_count,
            task_load_count,
            ktu_count,
            summary_count,
            invalidated_keys,
        )
        return RebuildResult(
            status="completed",
            processed_events=processed_events,
            batches_processed=batches_processed,
            skipped_events=skipped_events,
            dwell_time_records=dwell_count,
            task_load_records=task_load_count,
            ktu_records=ktu_count,
            summary_records=summary_count,
            cache_keys_invalidated=invalidated_keys,
            project_id=project_id,
            period_start=period_start,
            period_end=period_end,
            started_at=started_at,
            finished_at=finished_at,
        )

    @staticmethod
    def _build_action_log_filters(
        *,
        project_id: int | None,
        period_start: dt.date | None,
        period_end: dt.date | None,
    ) -> list[ColumnElement[bool]]:
        filters: list[ColumnElement[bool]] = []
        if project_id is not None:
            filters.append(ActionLogModel.project_id == project_id)
        if period_start is not None:
            filters.append(
                ActionLogModel.created_at >= dt.datetime.combine(period_start, dt.time.min),
            )
        if period_end is not None:
            next_day = dt.datetime.combine(period_end + dt.timedelta(days=1), dt.time.min)
            filters.append(ActionLogModel.created_at < next_day)
        return filters

    async def _fetch_action_batch(
        self,
        session: AsyncSession,
        *,
        project_id: int | None,
        period_start: dt.date | None,
        period_end: dt.date | None,
        last_created_at: dt.datetime | None,
        last_id: int | None,
        batch_size: int,
    ) -> list[ActionLogModel]:
        filters = self._build_action_log_filters(
            project_id=project_id,
            period_start=period_start,
            period_end=period_end,
        )
        if last_created_at is not None and last_id is not None:
            filters.append(
                or_(
                    ActionLogModel.created_at > last_created_at,
                    and_(
                        ActionLogModel.created_at == last_created_at,
                        ActionLogModel.id > last_id,
                    ),
                ),
            )
        stmt = (
            select(ActionLogModel)
            .where(*filters)
            .order_by(ActionLogModel.created_at.asc(), ActionLogModel.id.asc())
            .limit(batch_size)
        )
        return list((await session.scalars(stmt)).all())

    async def _clear_all_derived_tables(self, session: AsyncSession) -> None:
        await session.execute(delete(TaskDwellTimeModel))
        await session.execute(delete(UserTaskLoadModel))
        await session.execute(delete(KtuRecordModel))
        await session.execute(delete(AnalyticsSummaryModel))

    async def _scan_filtered_scope(
        self,
        session: AsyncSession,
        *,
        project_id: int | None,
        period_start: dt.date | None,
        period_end: dt.date | None,
        batch_size: int,
    ) -> _FilteredScanInfo:
        board_ids: set[int] = set()
        company_ids: set[int] = set()
        task_ids: set[int] = set()
        dates: set[dt.date] = set()
        user_ids: set[int] = set()

        last_created_at: dt.datetime | None = None
        last_id: int | None = None

        while True:
            batch = await self._fetch_action_batch(
                session,
                project_id=project_id,
                period_start=period_start,
                period_end=period_end,
                last_created_at=last_created_at,
                last_id=last_id,
                batch_size=batch_size,
            )
            if not batch:
                break

            batch_event_ids: list[str] = []
            batch_task_ids: set[int] = set()

            for row in batch:
                batch_event_ids.append(f"action_log:{row.id}")
                dates.add(row.created_at.date())
                user_ids.add(row.user_id)
                if row.board_id is not None:
                    board_ids.add(row.board_id)
                if row.company_id is not None:
                    company_ids.add(row.company_id)
                if row.entity_type.strip().lower() == "task":
                    batch_task_ids.add(row.entity_id)
                if isinstance(row.metadata_, Mapping):
                    for key in _AFFECTED_USER_KEYS:
                        uid = _extract_int(row.metadata_, key)
                        if uid is not None:
                            user_ids.add(uid)

            await self._delete_dedup_markers(
                session,
                event_ids=batch_event_ids,
                delete_task_load=True,
                delete_summary=True,
            )
            if batch_task_ids:
                await self._delete_task_state_markers(session, task_ids=batch_task_ids)
                if period_start is not None or period_end is not None:
                    task_ids.update(batch_task_ids)

            last_row = batch[-1]
            last_created_at = last_row.created_at
            last_id = last_row.id

        if project_id is not None:
            dwell_boards_stmt = (
                select(TaskDwellTimeModel.board_id)
                .where(TaskDwellTimeModel.project_id == project_id)
                .distinct()
            )
            for bid in (await session.scalars(dwell_boards_stmt)).all():
                if bid is not None:
                    board_ids.add(int(bid))

            load_users_stmt = (
                select(UserTaskLoadModel.user_id)
                .where(UserTaskLoadModel.project_id == project_id)
                .distinct()
            )
            for uid in (await session.scalars(load_users_stmt)).all():
                if uid is not None:
                    user_ids.add(int(uid))

            ktu_users_stmt = (
                select(KtuRecordModel.user_id)
                .where(KtuRecordModel.project_id == project_id)
                .distinct()
            )
            for uid in (await session.scalars(ktu_users_stmt)).all():
                if uid is not None:
                    user_ids.add(int(uid))

            existing_dates_filters: list[ColumnElement[bool]] = [
                AnalyticsSummaryModel.scope_type == "project",
                AnalyticsSummaryModel.scope_id == project_id,
                AnalyticsSummaryModel.period_start.is_not(None),
                AnalyticsSummaryModel.period_start.notin_(_MARKER_DATES),
            ]
            if period_start is not None:
                existing_dates_filters.append(AnalyticsSummaryModel.period_start >= period_start)
            if period_end is not None:
                existing_dates_filters.append(AnalyticsSummaryModel.period_end <= period_end)
            existing_dates_stmt = (
                select(AnalyticsSummaryModel.period_start).where(*existing_dates_filters).distinct()
            )
            for existing_day in (await session.scalars(existing_dates_stmt)).all():
                if existing_day is not None:
                    dates.add(existing_day)

        return _FilteredScanInfo(
            board_ids=board_ids,
            company_ids=company_ids,
            task_ids=task_ids,
            dates=dates,
            user_ids=user_ids,
        )

    @staticmethod
    async def _delete_task_state_markers(
        session: AsyncSession,
        *,
        task_ids: set[int],
    ) -> None:
        sorted_tasks = sorted(task_ids)
        for idx in range(0, len(sorted_tasks), _SQL_CHUNK_SIZE):
            task_chunk = sorted_tasks[idx : idx + _SQL_CHUNK_SIZE]
            await session.execute(
                delete(AnalyticsSummaryModel).where(
                    AnalyticsSummaryModel.scope_type == "system",
                    AnalyticsSummaryModel.scope_id.in_(task_chunk),
                    AnalyticsSummaryModel.period_start == _TASK_STATE_MARKER_DATE,
                    AnalyticsSummaryModel.period_end == _TASK_STATE_MARKER_DATE,
                ),
            )

    async def _clear_filtered_derived_tables(
        self,
        session: AsyncSession,
        *,
        project_id: int | None,
        board_ids: set[int],
        affected_dates: set[dt.date],
        period_start: dt.date | None,
        period_end: dt.date | None,
    ) -> set[tuple[ScopeType, int]]:
        cleared_scopes: set[tuple[ScopeType, int]] = set()

        dwell_filters: list[ColumnElement[bool]] = []
        if project_id is not None:
            dwell_filters.append(TaskDwellTimeModel.project_id == project_id)
        if period_start is not None:
            dwell_filters.append(
                TaskDwellTimeModel.entered_at >= dt.datetime.combine(period_start, dt.time.min),
            )
        if period_end is not None:
            next_day = dt.datetime.combine(period_end + dt.timedelta(days=1), dt.time.min)
            dwell_filters.append(TaskDwellTimeModel.entered_at < next_day)
        if dwell_filters:
            await session.execute(delete(TaskDwellTimeModel).where(*dwell_filters))

        load_filters: list[ColumnElement[bool]] = []
        if project_id is not None:
            load_filters.append(UserTaskLoadModel.project_id == project_id)
        if period_start is not None:
            load_filters.append(UserTaskLoadModel.date >= period_start)
        if period_end is not None:
            load_filters.append(UserTaskLoadModel.date <= period_end)
        if load_filters:
            await session.execute(delete(UserTaskLoadModel).where(*load_filters))

        ktu_filters: list[ColumnElement[bool]] = []
        if project_id is not None:
            ktu_filters.append(KtuRecordModel.project_id == project_id)
        if period_start is not None:
            ktu_filters.append(KtuRecordModel.period_end >= period_start)
        if period_end is not None:
            ktu_filters.append(KtuRecordModel.period_start <= period_end)
        if ktu_filters:
            await session.execute(delete(KtuRecordModel).where(*ktu_filters))

        summary_period_filters: list[ColumnElement[bool]] = []
        if period_start is not None:
            summary_period_filters.append(AnalyticsSummaryModel.period_start >= period_start)
        if period_end is not None:
            summary_period_filters.append(AnalyticsSummaryModel.period_end <= period_end)

        if project_id is not None:
            cleared_scopes.add(("project", project_id))
            proj_filters: list[ColumnElement[bool]] = [
                AnalyticsSummaryModel.scope_type == "project",
                AnalyticsSummaryModel.scope_id == project_id,
                *summary_period_filters,
            ]
            await session.execute(delete(AnalyticsSummaryModel).where(*proj_filters))

            sorted_boards = sorted(board_ids)
            for bid in sorted_boards:
                cleared_scopes.add(("board", bid))
            for idx in range(0, len(sorted_boards), _SQL_CHUNK_SIZE):
                board_chunk = sorted_boards[idx : idx + _SQL_CHUNK_SIZE]
                await session.execute(
                    delete(AnalyticsSummaryModel).where(
                        AnalyticsSummaryModel.scope_type == "board",
                        AnalyticsSummaryModel.scope_id.in_(board_chunk),
                        *summary_period_filters,
                    ),
                )

            if affected_dates:
                sorted_dates = sorted(affected_dates)
                for idx in range(0, len(sorted_dates), _SQL_CHUNK_SIZE):
                    date_chunk = sorted_dates[idx : idx + _SQL_CHUNK_SIZE]
                    cross_stmt = select(
                        AnalyticsSummaryModel.id,
                        AnalyticsSummaryModel.scope_type,
                        AnalyticsSummaryModel.scope_id,
                        AnalyticsSummaryModel.metric_key,
                    ).where(
                        AnalyticsSummaryModel.scope_type.in_(("system", "company", "user")),
                        AnalyticsSummaryModel.period_start.in_(date_chunk),
                        AnalyticsSummaryModel.period_end.in_(date_chunk),
                    )
                    cross_rows = (await session.execute(cross_stmt)).all()
                    ids_to_del: list[int] = []
                    for row_id, stype, sid, mkey in cross_rows:
                        if _is_summary_counter_key(str(mkey)):
                            ids_to_del.append(int(row_id))
                            cleared_scopes.add((cast(ScopeType, str(stype)), int(sid)))
                    for del_idx in range(0, len(ids_to_del), _SQL_CHUNK_SIZE):
                        await session.execute(
                            delete(AnalyticsSummaryModel).where(
                                AnalyticsSummaryModel.id.in_(
                                    ids_to_del[del_idx : del_idx + _SQL_CHUNK_SIZE],
                                ),
                            ),
                        )
        elif summary_period_filters:
            period_scope_stmt = (
                select(AnalyticsSummaryModel.scope_type, AnalyticsSummaryModel.scope_id)
                .where(
                    AnalyticsSummaryModel.period_start.is_not(None),
                    AnalyticsSummaryModel.period_start.notin_(_MARKER_DATES),
                    *summary_period_filters,
                )
                .distinct()
            )
            for stype, sid in (await session.execute(period_scope_stmt)).all():
                cleared_scopes.add((cast(ScopeType, str(stype)), int(sid)))
            await session.execute(
                delete(AnalyticsSummaryModel).where(
                    AnalyticsSummaryModel.period_start.is_not(None),
                    AnalyticsSummaryModel.period_start.notin_(_MARKER_DATES),
                    *summary_period_filters,
                ),
            )

        return cleared_scopes

    async def _delete_dedup_markers(
        self,
        session: AsyncSession,
        *,
        event_ids: Sequence[str],
        delete_task_load: bool,
        delete_summary: bool,
    ) -> None:
        if not event_ids:
            return
        tl_keys: list[str] = []
        sum_keys: list[str] = []
        for eid in event_ids:
            if delete_task_load:
                tl_key, _ = _task_load_dedup_key(eid)
                tl_keys.append(tl_key)
            if delete_summary:
                sum_key, _ = _summary_dedup_key(eid)
                sum_keys.append(sum_key)

        for idx in range(0, len(tl_keys), _SQL_CHUNK_SIZE):
            await session.execute(
                delete(AnalyticsSummaryModel).where(
                    AnalyticsSummaryModel.scope_type == "system",
                    AnalyticsSummaryModel.period_start == _TASK_LOAD_DEDUP_DATE,
                    AnalyticsSummaryModel.period_end == _TASK_LOAD_DEDUP_DATE,
                    AnalyticsSummaryModel.metric_key.in_(tl_keys[idx : idx + _SQL_CHUNK_SIZE]),
                ),
            )
        for idx in range(0, len(sum_keys), _SQL_CHUNK_SIZE):
            await session.execute(
                delete(AnalyticsSummaryModel).where(
                    AnalyticsSummaryModel.scope_type == "system",
                    AnalyticsSummaryModel.period_start == _SUMMARY_DEDUP_DATE,
                    AnalyticsSummaryModel.period_end == _SUMMARY_DEDUP_DATE,
                    AnalyticsSummaryModel.metric_key.in_(sum_keys[idx : idx + _SQL_CHUNK_SIZE]),
                ),
            )

    async def _restore_pre_period_task_states(
        self,
        session: AsyncSession,
        *,
        task_ids: set[int],
        period_start: dt.date,
        final_columns_cache: dict[tuple[str, int], frozenset[int]],
        project_final_columns: dict[int, set[int]],
        token: str | None,
        batch_size: int,
        tracked_tasks: dict[tuple[int, int], _TrackedKtuTask] | None = None,
    ) -> None:
        cutoff_dt = dt.datetime.combine(period_start, dt.time.min)
        states: dict[int, _PrePeriodTaskState] = {}

        sorted_tasks = sorted(task_ids)
        for idx in range(0, len(sorted_tasks), _SQL_CHUNK_SIZE):
            task_chunk = sorted_tasks[idx : idx + _SQL_CHUNK_SIZE]
            last_dt: dt.datetime | None = None
            last_id: int | None = None

            while True:
                filters: list[ColumnElement[bool]] = [
                    ActionLogModel.entity_type == "task",
                    ActionLogModel.entity_id.in_(task_chunk),
                    ActionLogModel.created_at < cutoff_dt,
                ]
                if last_dt is not None and last_id is not None:
                    filters.append(
                        or_(
                            ActionLogModel.created_at > last_dt,
                            and_(
                                ActionLogModel.created_at == last_dt,
                                ActionLogModel.id > last_id,
                            ),
                        ),
                    )
                stmt = (
                    select(ActionLogModel)
                    .where(*filters)
                    .order_by(ActionLogModel.created_at.asc(), ActionLogModel.id.asc())
                    .limit(batch_size)
                )
                prior_rows = list((await session.scalars(stmt)).all())
                if not prior_rows:
                    break

                for row in prior_rows:
                    state = states.setdefault(row.entity_id, _PrePeriodTaskState())
                    await self._apply_row_to_pre_period_state(
                        row=row,
                        state=state,
                        final_columns_cache=final_columns_cache,
                        project_final_columns=project_final_columns,
                        token=token,
                    )
                    if tracked_tasks is not None:
                        prior_payload = action_log_to_payload(row)
                        raw_meta = prior_payload.get("metadata")
                        prior_meta: Mapping[str, Any] = (
                            raw_meta if isinstance(raw_meta, Mapping) else {}
                        )
                        self._update_tracked_ktu_task(
                            action_type=row.action_type,
                            payload=prior_payload,
                            metadata=prior_meta,
                            task_id=row.entity_id,
                            row=row,
                            tracked_tasks=tracked_tasks,
                        )

                last_dt = prior_rows[-1].created_at
                last_id = prior_rows[-1].id

        summary_repo = AnalyticsSummaryRepository(session)
        for task_id, state in sorted(states.items()):
            if not state.exists:
                continue
            await self._persist_task_state(
                summary_repo=summary_repo,
                task_id=task_id,
                state=state,
                fallback_dt=cutoff_dt,
            )

    @staticmethod
    async def _persist_task_state(
        *,
        summary_repo: AnalyticsSummaryRepository,
        task_id: int,
        state: _PrePeriodTaskState,
        fallback_dt: dt.datetime,
    ) -> None:
        calc_dt = state.last_dt or fallback_dt
        state_values: dict[str, Decimal] = {
            "task_state.is_completed": Decimal("1" if state.is_completed else "0"),
            "task_state.is_deleted": Decimal("1" if state.is_deleted else "0"),
            "task_state.lifetime_counted": Decimal("1" if state.lifetime_counted else "0"),
            "task_state.lifetime_seconds": Decimal(state.lifetime_seconds),
        }
        if state.assignee_id is not None:
            state_values["task_state.assignee_id"] = Decimal(state.assignee_id)
        if state.created_ts is not None:
            state_values["task_state.created_ts"] = Decimal(state.created_ts)
        if state.completed_ts is not None:
            state_values["task_state.completed_ts"] = Decimal(state.completed_ts)

        for metric_key, metric_value in state_values.items():
            await summary_repo.upsert_summary(
                scope_type="system",
                scope_id=task_id,
                metric_key=metric_key,
                metric_value=metric_value,
                period_start=_TASK_STATE_MARKER_DATE,
                period_end=_TASK_STATE_MARKER_DATE,
                calculated_at=calc_dt,
                commit=False,
            )

    async def _load_task_state_as_pre_period(
        self,
        session: AsyncSession,
        task_id: int,
    ) -> _PrePeriodTaskState:
        state_map = await self._load_task_state_map(session, task_id)
        if not state_map:
            return _PrePeriodTaskState()
        return _PrePeriodTaskState(
            exists=True,
            is_completed=bool(state_map.get("task_state.is_completed", 0)),
            is_deleted=bool(state_map.get("task_state.is_deleted", 0)),
            assignee_id=state_map.get("task_state.assignee_id"),
            created_ts=state_map.get("task_state.created_ts"),
            completed_ts=state_map.get("task_state.completed_ts"),
            lifetime_counted=bool(state_map.get("task_state.lifetime_counted", 0)),
            lifetime_seconds=max(state_map.get("task_state.lifetime_seconds", 0), 0),
        )

    async def _fast_forward_post_period_task_states(
        self,
        session: AsyncSession,
        *,
        task_ids: set[int],
        period_end: dt.date,
        final_columns_cache: dict[tuple[str, int], frozenset[int]],
        project_final_columns: dict[int, set[int]],
        token: str | None,
        batch_size: int,
    ) -> None:
        next_day = dt.datetime.combine(period_end + dt.timedelta(days=1), dt.time.min)
        summary_repo = AnalyticsSummaryRepository(session)
        sorted_tasks = sorted(task_ids)

        for idx in range(0, len(sorted_tasks), _SQL_CHUNK_SIZE):
            task_chunk = sorted_tasks[idx : idx + _SQL_CHUNK_SIZE]
            states: dict[int, _PrePeriodTaskState] = {}
            last_dt: dt.datetime | None = None
            last_id: int | None = None

            while True:
                filters: list[ColumnElement[bool]] = [
                    ActionLogModel.entity_type == "task",
                    ActionLogModel.entity_id.in_(task_chunk),
                    ActionLogModel.created_at >= next_day,
                ]
                if last_dt is not None and last_id is not None:
                    filters.append(
                        or_(
                            ActionLogModel.created_at > last_dt,
                            and_(
                                ActionLogModel.created_at == last_dt,
                                ActionLogModel.id > last_id,
                            ),
                        ),
                    )
                stmt = (
                    select(ActionLogModel)
                    .where(*filters)
                    .order_by(ActionLogModel.created_at.asc(), ActionLogModel.id.asc())
                    .limit(batch_size)
                )
                post_rows = list((await session.scalars(stmt)).all())
                if not post_rows:
                    break

                for row in post_rows:
                    tid = row.entity_id
                    state = states.get(tid)
                    if state is None:
                        state = await self._load_task_state_as_pre_period(session, tid)
                        states[tid] = state
                    await self._apply_row_to_pre_period_state(
                        row=row,
                        state=state,
                        final_columns_cache=final_columns_cache,
                        project_final_columns=project_final_columns,
                        token=token,
                    )

                last_dt = post_rows[-1].created_at
                last_id = post_rows[-1].id

            for task_id, state in sorted(states.items()):
                if not state.exists:
                    continue
                await self._persist_task_state(
                    summary_repo=summary_repo,
                    task_id=task_id,
                    state=state,
                    fallback_dt=next_day,
                )

    async def _apply_row_to_pre_period_state(
        self,
        *,
        row: ActionLogModel,
        state: _PrePeriodTaskState,
        final_columns_cache: dict[tuple[str, int], frozenset[int]],
        project_final_columns: dict[int, set[int]],
        token: str | None,
    ) -> None:
        payload = action_log_to_payload(row)
        raw_meta = payload.get("metadata")
        metadata: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {}
        action_type = row.action_type
        state.last_dt = row.created_at
        event_ts = _dt_to_unix_ts(row.created_at)

        explicit_completed = _extract_bool(
            payload,
            "is_completed",
            "isCompleted",
            "was_completed",
            "wasCompleted",
            "is_final",
            "isFinal",
            metadata=metadata,
        )
        explicit_assignee = _extract_int(
            payload,
            "new_assignee_id",
            "newAssigneeId",
            "assignee_id",
            "assigneeId",
            "executor_id",
            "executorId",
            "assigned_to",
            "assignedTo",
            metadata=metadata,
        )

        if action_type in _DWELL_CREATED_EVENTS:
            is_comp = bool(explicit_completed)
            state.exists = True
            state.is_completed = is_comp
            state.is_deleted = False
            state.created_ts = event_ts
            state.assignee_id = explicit_assignee if explicit_assignee is not None else row.user_id
            if is_comp:
                state.completed_ts = event_ts
                state.lifetime_counted = True
                state.lifetime_seconds = 0
        elif action_type in _DWELL_COMPLETED_EVENTS:
            if not (state.exists and state.is_completed):
                state.exists = True
                state.is_completed = True
                state.completed_ts = event_ts
                if state.created_ts is not None:
                    state.lifetime_counted = True
                    state.lifetime_seconds = max(event_ts - state.created_ts, 0)
        elif action_type in _TASK_REOPENED_EVENTS:
            if not state.exists or state.is_completed:
                state.exists = True
                state.is_completed = False
                state.lifetime_counted = False
                state.lifetime_seconds = 0
        elif action_type in _TASK_DELETED_EVENTS:
            if not (state.exists and state.is_deleted):
                was_comp = (
                    explicit_completed if explicit_completed is not None else state.is_completed
                )
                state.exists = True
                state.is_completed = was_comp
                state.is_deleted = True
                if was_comp:
                    state.lifetime_counted = False
        elif action_type in _TASK_RESTORED_EVENTS:
            was_comp = explicit_completed if explicit_completed is not None else state.is_completed
            state.exists = True
            state.is_completed = was_comp
            state.is_deleted = False
            if (
                was_comp
                and state.created_ts is not None
                and state.completed_ts is not None
                and not state.lifetime_counted
            ):
                state.lifetime_counted = True
                state.lifetime_seconds = max(state.completed_ts - state.created_ts, 0)
        elif action_type in _TASK_ASSIGNED_EVENTS:
            if explicit_assignee is not None:
                state.exists = True
                state.assignee_id = explicit_assignee
        elif action_type in _DWELL_MOVED_EVENTS:
            is_final = _extract_bool(
                payload,
                "is_final",
                "isFinal",
                "new_column_is_final",
                "newColumnIsFinal",
                "to_final",
                "toFinal",
                "is_final_column",
                "isFinalColumn",
                metadata=metadata,
            )
            if is_final is None:
                final_ids = await self._resolve_final_columns(
                    board_id=row.board_id,
                    project_id=row.project_id,
                    final_columns_cache=final_columns_cache,
                    project_final_columns=project_final_columns,
                    token=token,
                )
                new_col = _extract_int(
                    payload,
                    "new_column_id",
                    "newColumnId",
                    "to_column_id",
                    "toColumnId",
                    "column_id",
                    "columnId",
                    metadata=metadata,
                )
                if final_ids and new_col is not None:
                    is_final = new_col in final_ids
            if is_final is not None and is_final != state.is_completed:
                state.exists = True
                if is_final:
                    state.is_completed = True
                    state.completed_ts = event_ts
                    if state.created_ts is not None:
                        state.lifetime_counted = True
                        state.lifetime_seconds = max(event_ts - state.created_ts, 0)
                else:
                    state.is_completed = False
                    state.lifetime_counted = False
                    state.lifetime_seconds = 0

    async def _resolve_final_columns(
        self,
        *,
        board_id: int | None,
        project_id: int | None,
        final_columns_cache: dict[tuple[str, int], frozenset[int]],
        project_final_columns: dict[int, set[int]],
        token: str | None,
    ) -> frozenset[int]:
        if self._php_client is None:
            return frozenset()

        cache_key: tuple[str, int] | None = None
        if board_id is not None:
            cache_key = ("board", board_id)
        elif project_id is not None:
            cache_key = ("project", project_id)
        if cache_key is None:
            return frozenset()

        cached = final_columns_cache.get(cache_key)
        if cached is not None:
            if project_id is not None and cached:
                project_final_columns.setdefault(project_id, set()).update(cached)
            return cached

        try:
            columns = (
                await self._php_client.get_board_columns(board_id, token=token)
                if board_id is not None
                else await self._php_client.get_project_columns(cast(int, project_id), token=token)
            )
        except PHPClientError as exc:
            logger.warning("Failed to load columns for %s=%s: %s", cache_key[0], cache_key[1], exc)
            final_columns_cache[cache_key] = frozenset()
            return frozenset()

        final_ids: set[int] = set()
        for col in columns:
            raw_id = col.get("id")
            if raw_id is None or isinstance(raw_id, bool):
                continue
            try:
                col_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            raw_final = col["isFinal"] if "isFinal" in col else col.get("is_final", False)
            if raw_final is True or str(raw_final).strip().lower() in {"true", "1", "yes"}:
                final_ids.add(col_id)

        resolved = frozenset(final_ids)
        final_columns_cache[cache_key] = resolved
        if project_id is not None and resolved:
            project_final_columns.setdefault(project_id, set()).update(resolved)
        return resolved

    async def _load_task_state_map(self, session: AsyncSession, task_id: int) -> dict[str, int]:
        stmt = select(AnalyticsSummaryModel).where(
            AnalyticsSummaryModel.scope_type == "system",
            AnalyticsSummaryModel.scope_id == task_id,
            AnalyticsSummaryModel.period_start == _TASK_STATE_MARKER_DATE,
            AnalyticsSummaryModel.period_end == _TASK_STATE_MARKER_DATE,
        )
        rows = list((await session.scalars(stmt)).all())
        return {row.metric_key: int(round(float(row.metric_value))) for row in rows}

    async def _enrich_move_final_flags(
        self,
        *,
        payload: dict[str, Any],
        metadata: Mapping[str, Any],
        row: ActionLogModel,
        final_columns_cache: dict[tuple[str, int], frozenset[int]],
        project_final_columns: dict[int, set[int]],
        token: str | None,
    ) -> None:
        has_final_flag = any(
            k in payload or k in metadata
            for k in (
                "is_final",
                "isFinal",
                "new_column_is_final",
                "newColumnIsFinal",
                "to_final",
                "toFinal",
                "is_final_column",
                "isFinalColumn",
            )
        )
        if has_final_flag:
            return
        final_ids = await self._resolve_final_columns(
            board_id=row.board_id,
            project_id=row.project_id,
            final_columns_cache=final_columns_cache,
            project_final_columns=project_final_columns,
            token=token,
        )
        if not final_ids:
            return
        old_col = _extract_int(
            payload,
            "old_column_id",
            "oldColumnId",
            "from_column_id",
            "fromColumnId",
            metadata=metadata,
        )
        new_col = _extract_int(
            payload,
            "new_column_id",
            "newColumnId",
            "to_column_id",
            "toColumnId",
            "column_id",
            "columnId",
            metadata=metadata,
        )
        if old_col is not None and "was_final" not in payload:
            payload["was_final"] = old_col in final_ids
        if new_col is not None:
            payload["is_final"] = new_col in final_ids

    async def _replay_single_event(
        self,
        *,
        session: AsyncSession,
        payload: dict[str, Any],
        row: ActionLogModel,
        dwell_repo: TaskDwellTimeRepository,
        dwell_calc: DwellTimeCalculator,
        task_load_calc: TaskLoadCalculator,
        summary_calc: SummaryCalculator,
        final_columns_cache: dict[tuple[str, int], frozenset[int]],
        project_final_columns: dict[int, set[int]],
        tracked_tasks: dict[tuple[int, int], _TrackedKtuTask],
        discovered_projects: set[int],
        discovered_project_periods: dict[tuple[int, dt.date, dt.date], dt.datetime],
        affected_boards: set[int],
        affected_companies: set[int],
        affected_users: set[int],
        affected_load_users: set[int],
        affected_summary_scopes: set[tuple[ScopeType, int]],
        affected_dates: set[dt.date],
        token: str | None,
    ) -> bool:
        action_type = row.action_type
        raw_metadata = payload.get("metadata")
        metadata: Mapping[str, Any] = raw_metadata if isinstance(raw_metadata, Mapping) else {}
        enriched_payload = dict(payload)

        task_id = _extract_int(payload, "task_id", "taskId", metadata=metadata)
        if task_id is None and row.entity_type.strip().lower() == "task":
            task_id = row.entity_id

        if action_type in _DWELL_MOVED_EVENTS:
            await self._enrich_move_final_flags(
                payload=enriched_payload,
                metadata=metadata,
                row=row,
                final_columns_cache=final_columns_cache,
                project_final_columns=project_final_columns,
                token=token,
            )

        local_affected_scopes: list[tuple[ScopeType, int, dt.date]] = []
        local_load_users: set[int] = set()

        try:
            async with session.begin_nested():
                await self._apply_dwell_time_event(
                    session=session,
                    action_type=action_type,
                    payload=enriched_payload,
                    metadata=metadata,
                    task_id=task_id,
                    row=row,
                    dwell_repo=dwell_repo,
                    dwell_calc=dwell_calc,
                )

                if action_type in _TASK_LOAD_SUPPORTED_EVENTS:
                    tl_payload = _adapt_payload_for_legacy_calculators(
                        enriched_payload,
                        action_type=action_type,
                        metadata=metadata,
                    )
                    if token is not None and not any(
                        k in tl_payload or k in metadata
                        for k in (
                            "token",
                            "access_token",
                            "accessToken",
                            "auth_token",
                            "authToken",
                        )
                    ):
                        tl_payload["token"] = token

                    if action_type in _DWELL_CREATED_EVENTS and not any(
                        k in tl_payload or k in metadata
                        for k in ("assignee_id", "assigneeId", "executor_id", "executorId")
                    ):
                        assigned_to_val = _extract_int(
                            tl_payload,
                            "assigned_to",
                            "assignedTo",
                            metadata=metadata,
                        )
                        if assigned_to_val is not None:
                            tl_payload["assignee_id"] = assigned_to_val

                    if action_type in _TASK_ASSIGNED_EVENTS and not any(
                        k in tl_payload or k in metadata
                        for k in (
                            "new_assignee_id",
                            "newAssigneeId",
                            "assignee_id",
                            "assigneeId",
                            "new_executor_id",
                            "newExecutorId",
                            "executor_id",
                            "executorId",
                        )
                    ):
                        assigned_to_val = _extract_int(
                            tl_payload,
                            "assigned_to",
                            "assignedTo",
                            metadata=metadata,
                        )
                        if assigned_to_val is not None:
                            tl_payload["new_assignee_id"] = assigned_to_val

                    if task_id is not None and action_type in (
                        _TASK_DELETED_EVENTS
                        | _TASK_RESTORED_EVENTS
                        | _DWELL_COMPLETED_EVENTS
                        | _TASK_REOPENED_EVENTS
                        | _DWELL_MOVED_EVENTS
                        | _TASK_ASSIGNED_EVENTS
                        | _TASK_UPDATED_EVENTS
                    ):
                        state_map = await self._load_task_state_map(session, task_id)
                        if state_map:
                            if action_type in (
                                _TASK_DELETED_EVENTS | _TASK_RESTORED_EVENTS
                            ) and not any(
                                k in tl_payload or k in metadata
                                for k in (
                                    "is_completed",
                                    "isCompleted",
                                    "was_completed",
                                    "wasCompleted",
                                )
                            ):
                                tl_payload["is_completed"] = bool(
                                    state_map.get("task_state.is_completed", 0),
                                )
                            if action_type in _TASK_ASSIGNED_EVENTS:
                                if (
                                    not any(
                                        k in tl_payload or k in metadata
                                        for k in (
                                            "old_assignee_id",
                                            "oldAssigneeId",
                                            "previous_assignee_id",
                                            "previousAssigneeId",
                                            "old_executor_id",
                                            "oldExecutorId",
                                            "old_user_id",
                                            "oldUserId",
                                        )
                                    )
                                    and "task_state.assignee_id" in state_map
                                ):
                                    tl_payload["old_assignee_id"] = state_map[
                                        "task_state.assignee_id"
                                    ]
                                if not any(
                                    k in tl_payload or k in metadata
                                    for k in (
                                        "is_completed",
                                        "isCompleted",
                                        "was_completed",
                                        "wasCompleted",
                                        "is_final",
                                        "isFinal",
                                    )
                                ):
                                    tl_payload["is_completed"] = bool(
                                        state_map.get("task_state.is_completed", 0),
                                    )
                            if action_type in _TASK_UPDATED_EVENTS and any(
                                k in tl_payload or k in metadata
                                for k in (
                                    "new_assignee_id",
                                    "newAssigneeId",
                                    "assignee_id",
                                    "assigneeId",
                                )
                            ):
                                if (
                                    not any(
                                        k in tl_payload or k in metadata
                                        for k in (
                                            "old_assignee_id",
                                            "oldAssigneeId",
                                            "previous_assignee_id",
                                            "previousAssigneeId",
                                        )
                                    )
                                    and "task_state.assignee_id" in state_map
                                ):
                                    tl_payload["old_assignee_id"] = state_map[
                                        "task_state.assignee_id"
                                    ]
                                if not any(
                                    k in tl_payload or k in metadata
                                    for k in (
                                        "is_completed",
                                        "isCompleted",
                                        "was_completed",
                                        "wasCompleted",
                                        "is_final",
                                        "isFinal",
                                    )
                                ):
                                    tl_payload["is_completed"] = bool(
                                        state_map.get("task_state.is_completed", 0),
                                    )
                            if (
                                action_type in _DWELL_MOVED_EVENTS
                                and "task_state.is_completed" in state_map
                                and not any(
                                    k in tl_payload or k in metadata
                                    for k in (
                                        "was_final",
                                        "wasFinal",
                                        "old_column_is_final",
                                        "oldColumnIsFinal",
                                        "from_final",
                                        "fromFinal",
                                    )
                                )
                            ):
                                tl_payload["was_final"] = bool(
                                    state_map["task_state.is_completed"],
                                )
                            if (
                                action_type not in (_TASK_ASSIGNED_EVENTS | _TASK_UPDATED_EVENTS)
                                and "assignee_id" not in tl_payload
                                and "assigneeId" not in tl_payload
                                and "assignee_id" not in metadata
                                and "assigneeId" not in metadata
                                and "task_state.assignee_id" in state_map
                            ):
                                tl_payload["assignee_id"] = state_map["task_state.assignee_id"]

                    await task_load_calc.handle_event(tl_payload)
                    self._collect_affected_users(
                        tl_payload,
                        metadata=metadata,
                        target=local_load_users,
                    )

                summary_payload = _adapt_payload_for_legacy_calculators(
                    enriched_payload,
                    action_type=action_type,
                    metadata=metadata,
                )
                local_affected_scopes = await summary_calc.handle_event(
                    summary_payload,
                    refresh_cache=False,
                )
        except (ValueError, PHPClientError) as exc:
            logger.warning(
                "Skipping action_log id=%d (action_type=%s) during rebuild: %s",
                row.id,
                action_type,
                exc,
            )
            return False

        event_date = row.created_at.date()
        affected_dates.add(event_date)
        affected_users.add(row.user_id)
        affected_users.update(local_load_users)
        affected_load_users.update(local_load_users)
        if row.board_id is not None:
            affected_boards.add(row.board_id)
        if row.company_id is not None:
            affected_companies.add(row.company_id)
        if row.project_id is not None:
            discovered_projects.add(row.project_id)
            p_start, p_end = _month_bounds(event_date)
            period_key = (row.project_id, p_start, p_end)
            prev_dt = discovered_project_periods.get(period_key)
            if prev_dt is None or row.created_at > prev_dt:
                discovered_project_periods[period_key] = row.created_at

        for scope_type, scope_id, _ev_date in local_affected_scopes:
            affected_summary_scopes.add((scope_type, scope_id))

        self._update_tracked_ktu_task(
            action_type=action_type,
            payload=enriched_payload,
            metadata=metadata,
            task_id=task_id,
            row=row,
            tracked_tasks=tracked_tasks,
        )
        return True

    async def _apply_dwell_time_event(
        self,
        *,
        session: AsyncSession,
        action_type: str,
        payload: Mapping[str, Any],
        metadata: Mapping[str, Any],
        task_id: int | None,
        row: ActionLogModel,
        dwell_repo: TaskDwellTimeRepository,
        dwell_calc: DwellTimeCalculator,
    ) -> None:
        if task_id is None:
            return

        if action_type in _DWELL_CREATED_EVENTS:
            col_id = _extract_int(payload, "column_id", "columnId", metadata=metadata)
            if col_id is not None and row.project_id is not None and row.board_id is not None:
                await dwell_calc.handle_task_created(
                    task_id=task_id,
                    column_id=col_id,
                    project_id=row.project_id,
                    board_id=row.board_id,
                    entered_at=row.created_at,
                    user_id=row.user_id,
                )
            return

        if action_type in _DWELL_MOVED_EVENTS:
            old_col = _extract_int(
                payload,
                "old_column_id",
                "oldColumnId",
                "from_column_id",
                "fromColumnId",
                metadata=metadata,
            )
            new_col = _extract_int(
                payload,
                "new_column_id",
                "newColumnId",
                "to_column_id",
                "toColumnId",
                "column_id",
                "columnId",
                metadata=metadata,
            )
            if (
                old_col is not None
                and new_col is not None
                and row.project_id is not None
                and row.board_id is not None
            ):
                await dwell_calc.handle_task_moved(
                    task_id=task_id,
                    old_column_id=old_col,
                    new_column_id=new_col,
                    project_id=row.project_id,
                    board_id=row.board_id,
                    moved_at=row.created_at,
                    user_id=row.user_id,
                )
            elif new_col is not None and row.project_id is not None and row.board_id is not None:
                await self._close_latest_open_interval(
                    session=session,
                    dwell_repo=dwell_repo,
                    task_id=task_id,
                    left_at=row.created_at,
                )
                await dwell_repo.open_interval(
                    task_id=task_id,
                    column_id=new_col,
                    project_id=row.project_id,
                    board_id=row.board_id,
                    entered_at=row.created_at,
                    user_id=row.user_id,
                )
            return

        if action_type in _DWELL_COMPLETED_EVENTS:
            await self._close_latest_open_interval(
                session=session,
                dwell_repo=dwell_repo,
                task_id=task_id,
                left_at=row.created_at,
            )

    @staticmethod
    async def _close_latest_open_interval(
        *,
        session: AsyncSession,
        dwell_repo: TaskDwellTimeRepository,
        task_id: int,
        left_at: dt.datetime,
    ) -> None:
        open_stmt = (
            select(TaskDwellTimeModel)
            .where(
                TaskDwellTimeModel.task_id == task_id,
                TaskDwellTimeModel.left_at.is_(None),
                TaskDwellTimeModel.entered_at <= left_at,
            )
            .order_by(TaskDwellTimeModel.entered_at.desc(), TaskDwellTimeModel.id.desc())
            .limit(1)
        )
        open_row = await session.scalar(open_stmt)
        if open_row is not None:
            await dwell_repo.close_interval(
                task_id=task_id,
                column_id=open_row.column_id,
                left_at=left_at,
                interval_id=open_row.id,
            )

    @staticmethod
    def _match_post_period_closing_interval(
        *,
        ev: ActionLogModel,
        task_open_rows: Sequence[TaskDwellTimeModel],
    ) -> TaskDwellTimeModel | None:
        if not task_open_rows:
            return None
        action_type = ev.action_type
        if action_type in _DWELL_COMPLETED_EVENTS:
            return task_open_rows[-1]
        if action_type not in _DWELL_MOVED_EVENTS:
            return None
        if ev.project_id is None or ev.board_id is None:
            return None

        payload = action_log_to_payload(ev)
        raw_meta = payload.get("metadata")
        metadata: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {}
        old_col = _extract_int(
            payload,
            "old_column_id",
            "oldColumnId",
            "from_column_id",
            "fromColumnId",
            metadata=metadata,
        )
        new_col = _extract_int(
            payload,
            "new_column_id",
            "newColumnId",
            "to_column_id",
            "toColumnId",
            "column_id",
            "columnId",
            metadata=metadata,
        )
        if old_col is not None and new_col is not None:
            if old_col == new_col:
                return None
            for open_row in reversed(task_open_rows):
                if open_row.column_id == old_col:
                    return open_row
            return None
        if new_col is not None:
            return task_open_rows[-1]
        return None

    async def _close_post_period_dwell_intervals(
        self,
        session: AsyncSession,
        *,
        project_id: int | None,
        period_start: dt.date | None,
        period_end: dt.date,
        dwell_repo: TaskDwellTimeRepository,
        batch_size: int,
    ) -> None:
        next_day = dt.datetime.combine(period_end + dt.timedelta(days=1), dt.time.min)
        dwell_filters: list[ColumnElement[bool]] = [
            TaskDwellTimeModel.left_at.is_(None),
            TaskDwellTimeModel.entered_at < next_day,
        ]
        if project_id is not None:
            dwell_filters.append(TaskDwellTimeModel.project_id == project_id)
        if period_start is not None:
            dwell_filters.append(
                TaskDwellTimeModel.entered_at >= dt.datetime.combine(period_start, dt.time.min),
            )

        closing_action_types = tuple(sorted(_DWELL_MOVED_EVENTS | _DWELL_COMPLETED_EVENTS))
        last_open_id = 0

        while True:
            open_stmt = (
                select(TaskDwellTimeModel)
                .where(*dwell_filters, TaskDwellTimeModel.id > last_open_id)
                .order_by(TaskDwellTimeModel.id.asc())
                .limit(batch_size)
            )
            open_rows = list((await session.scalars(open_stmt)).all())
            if not open_rows:
                break
            last_open_id = open_rows[-1].id

            open_by_task: dict[int, list[TaskDwellTimeModel]] = {}
            for open_row in open_rows:
                open_by_task.setdefault(open_row.task_id, []).append(open_row)
            for rows_list in open_by_task.values():
                rows_list.sort(key=lambda r: (r.entered_at, r.id))

            all_open_task_ids = sorted(open_by_task.keys())
            for chunk_idx in range(0, len(all_open_task_ids), _SQL_CHUNK_SIZE):
                chunk_open_by_task: dict[int, list[TaskDwellTimeModel]] = {
                    tid: open_by_task[tid]
                    for tid in all_open_task_ids[chunk_idx : chunk_idx + _SQL_CHUNK_SIZE]
                }
                last_dt: dt.datetime | None = None
                last_ev_id: int | None = None

                while chunk_open_by_task:
                    ev_filters: list[ColumnElement[bool]] = [
                        ActionLogModel.entity_type == "task",
                        ActionLogModel.entity_id.in_(sorted(chunk_open_by_task.keys())),
                        ActionLogModel.action_type.in_(closing_action_types),
                        ActionLogModel.created_at >= next_day,
                    ]
                    if last_dt is not None and last_ev_id is not None:
                        ev_filters.append(
                            or_(
                                ActionLogModel.created_at > last_dt,
                                and_(
                                    ActionLogModel.created_at == last_dt,
                                    ActionLogModel.id > last_ev_id,
                                ),
                            ),
                        )
                    ev_stmt = (
                        select(ActionLogModel)
                        .where(*ev_filters)
                        .order_by(ActionLogModel.created_at.asc(), ActionLogModel.id.asc())
                        .limit(batch_size)
                    )
                    ev_batch = list((await session.scalars(ev_stmt)).all())
                    if not ev_batch:
                        break

                    for ev in ev_batch:
                        task_open_rows = chunk_open_by_task.get(ev.entity_id)
                        if not task_open_rows:
                            continue
                        target_row = self._match_post_period_closing_interval(
                            ev=ev,
                            task_open_rows=task_open_rows,
                        )
                        if target_row is None:
                            continue
                        await dwell_repo.close_interval(
                            task_id=target_row.task_id,
                            column_id=target_row.column_id,
                            left_at=ev.created_at,
                            interval_id=target_row.id,
                        )
                        task_open_rows.remove(target_row)
                        if not task_open_rows:
                            del chunk_open_by_task[ev.entity_id]

                    last_dt = ev_batch[-1].created_at
                    last_ev_id = ev_batch[-1].id

    @staticmethod
    def _collect_affected_users(
        payload: Mapping[str, Any],
        *,
        metadata: Mapping[str, Any],
        target: set[int],
    ) -> None:
        for key in _AFFECTED_USER_KEYS:
            uid = _extract_int(payload, key, metadata=metadata)
            if uid is not None:
                target.add(uid)

    @staticmethod
    def _update_tracked_ktu_task(
        *,
        action_type: str,
        payload: Mapping[str, Any],
        metadata: Mapping[str, Any],
        task_id: int | None,
        row: ActionLogModel,
        tracked_tasks: dict[tuple[int, int], _TrackedKtuTask],
    ) -> None:
        if task_id is None or row.project_id is None:
            return

        key = (row.project_id, task_id)
        tracked = tracked_tasks.get(key)
        if tracked is None:
            tracked = _TrackedKtuTask(task_id=task_id, project_id=row.project_id)
            tracked_tasks[key] = tracked

        tracked.updated_at = row.created_at
        if tracked.created_at is None:
            tracked.created_at = row.created_at

        assignee = _extract_int(
            payload,
            "new_assignee_id",
            "newAssigneeId",
            "assignee_id",
            "assigneeId",
            "assigned_to",
            "assignedTo",
            metadata=metadata,
        )
        if assignee is not None:
            tracked.assignee_id = assignee
        elif tracked.assignee_id is None and action_type in (
            _DWELL_CREATED_EVENTS | _DWELL_COMPLETED_EVENTS
        ):
            tracked.assignee_id = row.user_id

        for sp_key in ("storyPoints", "story_points", "sp"):
            if sp_key in metadata and metadata[sp_key] is not None:
                tracked.story_points = metadata[sp_key]
                break
        if "complexity" in metadata and metadata["complexity"] is not None:
            tracked.complexity = metadata["complexity"]
        if "difficulty" in metadata and metadata["difficulty"] is not None:
            tracked.difficulty = metadata["difficulty"]

        raw_stickers = metadata.get("stickers")
        if isinstance(raw_stickers, list):
            tracked.stickers = [dict(s) for s in raw_stickers if isinstance(s, Mapping)]

        if action_type in _STICKER_ATTACHED_EVENTS:
            raw_sticker = metadata.get("sticker")
            if isinstance(raw_sticker, Mapping):
                tracked.stickers.append(dict(raw_sticker))
            elif any(
                k in metadata for k in ("name", "stickerName", "sp", "storyPoints", "value", "data")
            ):
                sticker_entry: dict[str, Any] = {
                    "name": metadata.get("name") or metadata.get("stickerName") or "SP",
                }
                if "data" in metadata:
                    sticker_entry["data"] = metadata["data"]
                elif "sp" in metadata or "storyPoints" in metadata:
                    sticker_entry["data"] = {
                        "value": metadata.get("sp") or metadata.get("storyPoints"),
                    }
                elif "value" in metadata:
                    sticker_entry["data"] = {"value": metadata["value"]}
                tracked.stickers.append(sticker_entry)

        if action_type in _DWELL_CREATED_EVENTS:
            tracked.created_at = row.created_at
            tracked.is_deleted = False
            col_id = _extract_int(payload, "column_id", "columnId", metadata=metadata)
            if col_id is not None:
                tracked.column_id = col_id
            is_comp = _extract_bool(
                payload,
                "is_completed",
                "isCompleted",
                "is_final",
                "isFinal",
                metadata=metadata,
            )
            if is_comp is not None:
                tracked.is_completed = is_comp
                if is_comp:
                    tracked.completed_at = row.created_at
        elif action_type in _DWELL_MOVED_EVENTS:
            new_col = _extract_int(
                payload,
                "new_column_id",
                "newColumnId",
                "to_column_id",
                "toColumnId",
                "column_id",
                "columnId",
                metadata=metadata,
            )
            if new_col is not None:
                tracked.column_id = new_col
            is_final = _extract_bool(
                payload,
                "is_final",
                "isFinal",
                "new_column_is_final",
                "newColumnIsFinal",
                "to_final",
                "toFinal",
                metadata=metadata,
            )
            if is_final is not None:
                tracked.is_completed = is_final
                tracked.completed_at = row.created_at if is_final else None
        elif action_type in _DWELL_COMPLETED_EVENTS:
            tracked.is_completed = True
            tracked.completed_at = row.created_at
        elif action_type in _TASK_REOPENED_EVENTS:
            tracked.is_completed = False
            tracked.completed_at = None
        elif action_type in _TASK_DELETED_EVENTS:
            tracked.is_deleted = True
        elif action_type in _TASK_RESTORED_EVENTS:
            tracked.is_deleted = False

    async def _compute_projectless_users_load(
        self,
        session: AsyncSession,
        *,
        user_ids: set[int],
        final_columns_cache: dict[tuple[str, int], frozenset[int]],
        project_final_columns: dict[int, set[int]],
        batch_size: int,
        token: str | None,
    ) -> dict[int, dict[dt.date, tuple[int, int, int]]]:
        if not user_ids:
            return {}

        task_states: dict[int, _ProjectlessTaskState] = {}
        user_counts: dict[int, tuple[int, int, int]] = {}
        by_user_date: dict[int, dict[dt.date, tuple[int, int, int]]] = {}

        def _apply_delta(
            uid: int | None,
            day: dt.date,
            total_delta: int,
            active_delta: int,
            completed_delta: int,
        ) -> None:
            if uid is None or uid not in user_ids:
                return
            base_total, base_active, base_completed = user_counts.get(uid, (0, 0, 0))
            new_active = max(base_active + active_delta, 0)
            new_completed = max(base_completed + completed_delta, 0)
            raw_total = max(base_total + total_delta, 0)
            new_total = max(raw_total, new_active + new_completed)
            updated = (new_total, new_active, new_completed)
            user_counts[uid] = updated
            by_user_date.setdefault(uid, {})[day] = updated

        last_dt: dt.datetime | None = None
        last_id: int | None = None

        while True:
            filters: list[ColumnElement[bool]] = [
                ActionLogModel.project_id.is_(None),
                ActionLogModel.entity_type == "task",
            ]
            if last_dt is not None and last_id is not None:
                filters.append(
                    or_(
                        ActionLogModel.created_at > last_dt,
                        and_(
                            ActionLogModel.created_at == last_dt,
                            ActionLogModel.id > last_id,
                        ),
                    ),
                )
            stmt = (
                select(ActionLogModel)
                .where(*filters)
                .order_by(ActionLogModel.created_at.asc(), ActionLogModel.id.asc())
                .limit(batch_size)
            )
            batch = list((await session.scalars(stmt)).all())
            if not batch:
                break

            for row in batch:
                action = row.action_type
                if action not in _TASK_LOAD_SUPPORTED_EVENTS:
                    continue
                payload = action_log_to_payload(row)
                raw_meta = payload.get("metadata")
                meta: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {}
                tid = row.entity_id
                day = row.created_at.date()
                state = task_states.setdefault(tid, _ProjectlessTaskState())

                try:
                    explicit_completed = _extract_bool(
                        payload,
                        "is_completed",
                        "isCompleted",
                        "was_completed",
                        "wasCompleted",
                        "is_final",
                        "isFinal",
                        metadata=meta,
                    )

                    if action in _DWELL_CREATED_EVENTS:
                        uid = _extract_strict_int(
                            payload,
                            "assignee_id",
                            "assigneeId",
                            "executor_id",
                            "executorId",
                            "assigned_to",
                            "assignedTo",
                            "user_id",
                            "userId",
                            metadata=meta,
                        )
                        is_comp = bool(explicit_completed)
                        state.exists = True
                        state.assignee_id = uid
                        state.is_completed = is_comp
                        state.is_deleted = False
                        _apply_delta(
                            uid,
                            day,
                            1,
                            0 if is_comp else 1,
                            1 if is_comp else 0,
                        )
                    elif action in _TASK_ASSIGNED_EVENTS:
                        old_uid = _extract_strict_int(
                            payload,
                            "old_assignee_id",
                            "oldAssigneeId",
                            "previous_assignee_id",
                            "previousAssigneeId",
                            "old_executor_id",
                            "oldExecutorId",
                            "old_user_id",
                            "oldUserId",
                            metadata=meta,
                        )
                        new_uid = _extract_strict_int(
                            payload,
                            "new_assignee_id",
                            "newAssigneeId",
                            "assignee_id",
                            "assigneeId",
                            "new_executor_id",
                            "newExecutorId",
                            "executor_id",
                            "executorId",
                            "assigned_to",
                            "assignedTo",
                            metadata=meta,
                        )
                        if old_uid is None and state.exists:
                            old_uid = state.assignee_id
                        if new_uid is None and old_uid is None:
                            new_uid = row.user_id
                        is_comp = (
                            explicit_completed
                            if explicit_completed is not None
                            else state.is_completed
                        )
                        if old_uid != new_uid:
                            if old_uid is not None:
                                _apply_delta(
                                    old_uid,
                                    day,
                                    -1,
                                    0 if is_comp else -1,
                                    -1 if is_comp else 0,
                                )
                            if new_uid is not None:
                                _apply_delta(
                                    new_uid,
                                    day,
                                    1,
                                    0 if is_comp else 1,
                                    1 if is_comp else 0,
                                )
                        if new_uid is not None:
                            state.exists = True
                            state.assignee_id = new_uid
                    elif action in _TASK_UPDATED_EVENTS:
                        old_uid = _extract_strict_int(
                            payload,
                            "old_assignee_id",
                            "oldAssigneeId",
                            "previous_assignee_id",
                            "previousAssigneeId",
                            metadata=meta,
                        )
                        new_uid = _extract_strict_int(
                            payload,
                            "new_assignee_id",
                            "newAssigneeId",
                            "assignee_id",
                            "assigneeId",
                            metadata=meta,
                        )
                        if old_uid is None and new_uid is not None and state.exists:
                            old_uid = state.assignee_id
                        if (old_uid is not None or new_uid is not None) and old_uid != new_uid:
                            is_comp = (
                                explicit_completed
                                if explicit_completed is not None
                                else state.is_completed
                            )
                            if old_uid is not None:
                                _apply_delta(
                                    old_uid,
                                    day,
                                    -1,
                                    0 if is_comp else -1,
                                    -1 if is_comp else 0,
                                )
                            if new_uid is not None:
                                _apply_delta(
                                    new_uid,
                                    day,
                                    1,
                                    0 if is_comp else 1,
                                    1 if is_comp else 0,
                                )
                            if new_uid is not None:
                                state.exists = True
                                state.assignee_id = new_uid
                    elif action in _DWELL_COMPLETED_EVENTS:
                        uid = _extract_strict_int(
                            payload,
                            "assignee_id",
                            "assigneeId",
                            "executor_id",
                            "executorId",
                            metadata=meta,
                        )
                        if uid is None:
                            uid = (
                                state.assignee_id if state.assignee_id is not None else row.user_id
                            )
                        state.exists = True
                        state.is_completed = True
                        _apply_delta(uid, day, 0, -1, 1)
                    elif action in _TASK_REOPENED_EVENTS:
                        uid = _extract_strict_int(
                            payload,
                            "assignee_id",
                            "assigneeId",
                            "executor_id",
                            "executorId",
                            metadata=meta,
                        )
                        if uid is None:
                            uid = (
                                state.assignee_id if state.assignee_id is not None else row.user_id
                            )
                        state.exists = True
                        state.is_completed = False
                        _apply_delta(uid, day, 0, 1, -1)
                    elif action in _TASK_DELETED_EVENTS:
                        uid = _extract_strict_int(
                            payload,
                            "assignee_id",
                            "assigneeId",
                            "executor_id",
                            "executorId",
                            metadata=meta,
                        )
                        if uid is None:
                            uid = (
                                state.assignee_id if state.assignee_id is not None else row.user_id
                            )
                        is_comp = (
                            explicit_completed
                            if explicit_completed is not None
                            else state.is_completed
                        )
                        state.exists = True
                        state.is_completed = is_comp
                        state.is_deleted = True
                        _apply_delta(
                            uid,
                            day,
                            -1,
                            0 if is_comp else -1,
                            -1 if is_comp else 0,
                        )
                    elif action in _TASK_RESTORED_EVENTS:
                        uid = _extract_strict_int(
                            payload,
                            "assignee_id",
                            "assigneeId",
                            "executor_id",
                            "executorId",
                            metadata=meta,
                        )
                        if uid is None:
                            uid = (
                                state.assignee_id if state.assignee_id is not None else row.user_id
                            )
                        is_comp = (
                            explicit_completed
                            if explicit_completed is not None
                            else state.is_completed
                        )
                        state.exists = True
                        state.is_completed = is_comp
                        state.is_deleted = False
                        _apply_delta(
                            uid,
                            day,
                            1,
                            0 if is_comp else 1,
                            1 if is_comp else 0,
                        )
                    elif action in _DWELL_MOVED_EVENTS:
                        uid = _extract_strict_int(
                            payload,
                            "assignee_id",
                            "assigneeId",
                            "executor_id",
                            "executorId",
                            metadata=meta,
                        )
                        if uid is None:
                            uid = (
                                state.assignee_id if state.assignee_id is not None else row.user_id
                            )
                        move_payload = dict(payload)
                        await self._enrich_move_final_flags(
                            payload=move_payload,
                            metadata=meta,
                            row=row,
                            final_columns_cache=final_columns_cache,
                            project_final_columns=project_final_columns,
                            token=token,
                        )
                        was_final = _extract_bool(
                            move_payload,
                            "was_final",
                            "wasFinal",
                            "old_column_is_final",
                            "oldColumnIsFinal",
                            "from_final",
                            "fromFinal",
                            metadata=meta,
                        )
                        is_final = _extract_bool(
                            move_payload,
                            "is_final",
                            "isFinal",
                            "new_column_is_final",
                            "newColumnIsFinal",
                            "to_final",
                            "toFinal",
                            "is_final_column",
                            "isFinalColumn",
                            metadata=meta,
                        )
                        resolved_was_final = (
                            was_final if was_final is not None else state.is_completed
                        )
                        resolved_is_final = is_final if is_final is not None else False
                        if resolved_was_final != resolved_is_final:
                            state.exists = True
                            state.is_completed = resolved_is_final
                            if resolved_is_final:
                                _apply_delta(uid, day, 0, -1, 1)
                            else:
                                _apply_delta(uid, day, 0, 1, -1)
                except ValueError as exc:
                    logger.warning(
                        "Skipping malformed projectless task_load event id=%d during rebuild: %s",
                        row.id,
                        exc,
                    )

            last_dt = batch[-1].created_at
            last_id = batch[-1].id

        return by_user_date

    async def _recompute_user_total_load_slices(
        self,
        session: AsyncSession,
        *,
        task_load_repo: UserTaskLoadRepository,
        user_ids: set[int],
        final_columns_cache: dict[tuple[str, int], frozenset[int]],
        project_final_columns: dict[int, set[int]],
        batch_size: int,
        token: str | None,
    ) -> None:
        if not user_ids:
            return

        projectless_by_user = await self._compute_projectless_users_load(
            session,
            user_ids=user_ids,
            final_columns_cache=final_columns_cache,
            project_final_columns=project_final_columns,
            batch_size=batch_size,
            token=token,
        )

        for user_id in sorted(user_ids):
            stmt = (
                select(UserTaskLoadModel)
                .where(UserTaskLoadModel.user_id == user_id)
                .order_by(UserTaskLoadModel.date.asc(), UserTaskLoadModel.id.asc())
            )
            rows = list((await session.scalars(stmt)).all())

            by_date_projects: dict[dt.date, dict[int, tuple[int, int, int]]] = {}
            existing_total_dates: set[dt.date] = set()
            for row in rows:
                if row.project_id is None:
                    existing_total_dates.add(row.date)
                else:
                    by_date_projects.setdefault(row.date, {})[row.project_id] = (
                        row.total_tasks,
                        row.active_tasks,
                        row.completed_tasks,
                    )

            projectless_by_date = projectless_by_user.get(user_id, {})
            for p_day, counts in projectless_by_date.items():
                by_date_projects.setdefault(p_day, {})[0] = counts

            all_dates = sorted(set(by_date_projects.keys()) | existing_total_dates)
            latest_by_project: dict[int, tuple[int, int, int]] = {}
            stale_null_dates: list[dt.date] = []

            for day in all_dates:
                day_projects = by_date_projects.get(day)
                if day_projects:
                    latest_by_project.update(day_projects)

                if not latest_by_project or day not in by_date_projects:
                    if day in existing_total_dates:
                        stale_null_dates.append(day)
                    continue

                sum_total = sum(vals[0] for vals in latest_by_project.values())
                sum_active = sum(vals[1] for vals in latest_by_project.values())
                sum_completed = sum(vals[2] for vals in latest_by_project.values())
                await task_load_repo.upsert_daily_load(
                    user_id=user_id,
                    project_id=None,
                    date=day,
                    total_tasks=sum_total,
                    active_tasks=sum_active,
                    completed_tasks=sum_completed,
                    commit=False,
                )

            if stale_null_dates:
                for idx in range(0, len(stale_null_dates), _SQL_CHUNK_SIZE):
                    await session.execute(
                        delete(UserTaskLoadModel).where(
                            UserTaskLoadModel.user_id == user_id,
                            UserTaskLoadModel.project_id.is_(None),
                            UserTaskLoadModel.date.in_(
                                stale_null_dates[idx : idx + _SQL_CHUNK_SIZE],
                            ),
                        ),
                    )

    async def _reconcile_cross_project_summaries_on_dates(
        self,
        session: AsyncSession,
        *,
        project_id: int,
        project_boards: set[int],
        dates: set[dt.date],
        summary_calc: SummaryCalculator,
        final_columns_cache: dict[tuple[str, int], frozenset[int]],
        project_final_columns: dict[int, set[int]],
        affected_summary_scopes: set[tuple[ScopeType, int]],
        batch_size: int,
        token: str | None,
    ) -> None:
        if not dates:
            return

        for day in sorted(dates):
            day_start = dt.datetime.combine(day, dt.time.min)
            day_end = dt.datetime.combine(day + dt.timedelta(days=1), dt.time.min)

            day_other_project_ids: set[int] = set()
            day_other_board_ids: set[int] = set()
            day_other_task_ids: set[int] = set()
            has_events = False

            last_dt: dt.datetime | None = None
            last_id: int | None = None
            while True:
                scan_filters: list[ColumnElement[bool]] = [
                    or_(
                        ActionLogModel.project_id.is_(None),
                        ActionLogModel.project_id != project_id,
                    ),
                    ActionLogModel.created_at >= day_start,
                    ActionLogModel.created_at < day_end,
                ]
                if last_dt is not None and last_id is not None:
                    scan_filters.append(
                        or_(
                            ActionLogModel.created_at > last_dt,
                            and_(
                                ActionLogModel.created_at == last_dt,
                                ActionLogModel.id > last_id,
                            ),
                        ),
                    )
                scan_stmt = (
                    select(
                        ActionLogModel.id,
                        ActionLogModel.created_at,
                        ActionLogModel.project_id,
                        ActionLogModel.board_id,
                        ActionLogModel.entity_type,
                        ActionLogModel.entity_id,
                    )
                    .where(*scan_filters)
                    .order_by(ActionLogModel.created_at.asc(), ActionLogModel.id.asc())
                    .limit(batch_size)
                )
                scan_batch = (await session.execute(scan_stmt)).all()
                if not scan_batch:
                    break

                has_events = True
                batch_event_ids: list[str] = []
                for row_id, _row_dt, row_pid, row_bid, row_etype, row_eid in scan_batch:
                    batch_event_ids.append(f"action_log:{row_id}")
                    if row_pid is not None:
                        day_other_project_ids.add(int(row_pid))
                    if row_bid is not None and int(row_bid) not in project_boards:
                        day_other_board_ids.add(int(row_bid))
                    if str(row_etype).strip().lower() == "task":
                        day_other_task_ids.add(int(row_eid))

                await self._delete_dedup_markers(
                    session,
                    event_ids=batch_event_ids,
                    delete_task_load=False,
                    delete_summary=True,
                )
                last_id = int(scan_batch[-1][0])
                last_dt = scan_batch[-1][1]

            if not has_events:
                continue

            saved_day_rows = await self._snapshot_scoped_summary_rows(
                session,
                project_ids=day_other_project_ids,
                board_ids=day_other_board_ids,
                dates=[day],
                task_ids=day_other_task_ids,
            )

            if day_other_task_ids:
                await self._delete_task_state_markers(session, task_ids=day_other_task_ids)
                await self._restore_pre_period_task_states(
                    session,
                    task_ids=day_other_task_ids,
                    period_start=day,
                    final_columns_cache=final_columns_cache,
                    project_final_columns=project_final_columns,
                    token=token,
                    batch_size=batch_size,
                )

            replay_dt: dt.datetime | None = None
            replay_id: int | None = None
            while True:
                replay_filters: list[ColumnElement[bool]] = [
                    or_(
                        ActionLogModel.project_id.is_(None),
                        ActionLogModel.project_id != project_id,
                    ),
                    ActionLogModel.created_at >= day_start,
                    ActionLogModel.created_at < day_end,
                ]
                if replay_dt is not None and replay_id is not None:
                    replay_filters.append(
                        or_(
                            ActionLogModel.created_at > replay_dt,
                            and_(
                                ActionLogModel.created_at == replay_dt,
                                ActionLogModel.id > replay_id,
                            ),
                        ),
                    )
                replay_stmt = (
                    select(ActionLogModel)
                    .where(*replay_filters)
                    .order_by(ActionLogModel.created_at.asc(), ActionLogModel.id.asc())
                    .limit(batch_size)
                )
                replay_batch = list((await session.scalars(replay_stmt)).all())
                if not replay_batch:
                    break

                for row in replay_batch:
                    payload = action_log_to_payload(row)
                    raw_meta = payload.get("metadata")
                    metadata: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {}
                    if row.action_type in _DWELL_MOVED_EVENTS:
                        await self._enrich_move_final_flags(
                            payload=payload,
                            metadata=metadata,
                            row=row,
                            final_columns_cache=final_columns_cache,
                            project_final_columns=project_final_columns,
                            token=token,
                        )
                    try:
                        summary_payload = _adapt_payload_for_legacy_calculators(
                            payload,
                            action_type=row.action_type,
                            metadata=metadata,
                        )
                        async with session.begin_nested():
                            replayed_scopes = await summary_calc.handle_event(
                                summary_payload,
                                refresh_cache=False,
                            )
                        for st, sid, _ev_date in replayed_scopes:
                            if st in ("system", "company", "user"):
                                affected_summary_scopes.add((st, sid))
                    except ValueError as exc:
                        logger.warning(
                            "Skipping cross-project summary event id=%d during rebuild: %s",
                            row.id,
                            exc,
                        )

                replay_dt = replay_batch[-1].created_at
                replay_id = replay_batch[-1].id

            await self._restore_scoped_summary_rows(
                session,
                project_ids=day_other_project_ids,
                board_ids=day_other_board_ids,
                dates=[day],
                task_ids=day_other_task_ids,
                saved_rows=saved_day_rows,
            )

    async def _snapshot_scoped_summary_rows(
        self,
        session: AsyncSession,
        *,
        project_ids: set[int],
        board_ids: set[int],
        dates: Sequence[dt.date],
        task_ids: set[int],
    ) -> list[_SummarySnapshotRow]:
        rows: list[AnalyticsSummaryModel] = []
        if project_ids:
            sorted_pids = sorted(project_ids)
            for idx in range(0, len(sorted_pids), _SQL_CHUNK_SIZE):
                pid_chunk = sorted_pids[idx : idx + _SQL_CHUNK_SIZE]
                stmt = select(AnalyticsSummaryModel).where(
                    AnalyticsSummaryModel.scope_type == "project",
                    AnalyticsSummaryModel.scope_id.in_(pid_chunk),
                    or_(
                        AnalyticsSummaryModel.period_start.is_(None),
                        AnalyticsSummaryModel.period_start.in_(dates),
                    ),
                )
                rows.extend((await session.scalars(stmt)).all())
        if board_ids:
            sorted_bids = sorted(board_ids)
            for idx in range(0, len(sorted_bids), _SQL_CHUNK_SIZE):
                bid_chunk = sorted_bids[idx : idx + _SQL_CHUNK_SIZE]
                stmt = select(AnalyticsSummaryModel).where(
                    AnalyticsSummaryModel.scope_type == "board",
                    AnalyticsSummaryModel.scope_id.in_(bid_chunk),
                    or_(
                        AnalyticsSummaryModel.period_start.is_(None),
                        AnalyticsSummaryModel.period_start.in_(dates),
                    ),
                )
                rows.extend((await session.scalars(stmt)).all())
        if task_ids:
            sorted_tids = sorted(task_ids)
            for idx in range(0, len(sorted_tids), _SQL_CHUNK_SIZE):
                tid_chunk = sorted_tids[idx : idx + _SQL_CHUNK_SIZE]
                stmt = select(AnalyticsSummaryModel).where(
                    AnalyticsSummaryModel.scope_type == "system",
                    AnalyticsSummaryModel.scope_id.in_(tid_chunk),
                    AnalyticsSummaryModel.period_start == _TASK_STATE_MARKER_DATE,
                    AnalyticsSummaryModel.period_end == _TASK_STATE_MARKER_DATE,
                )
                rows.extend((await session.scalars(stmt)).all())

        return [
            _SummarySnapshotRow(
                scope_type=row.scope_type,
                scope_id=row.scope_id,
                metric_key=row.metric_key,
                metric_value=Decimal(row.metric_value),
                period_start=row.period_start,
                period_end=row.period_end,
                calculated_at=row.calculated_at,
            )
            for row in rows
        ]

    async def _restore_scoped_summary_rows(
        self,
        session: AsyncSession,
        *,
        project_ids: set[int],
        board_ids: set[int],
        dates: Sequence[dt.date],
        task_ids: set[int],
        saved_rows: Sequence[_SummarySnapshotRow],
    ) -> None:
        if project_ids:
            sorted_pids = sorted(project_ids)
            for idx in range(0, len(sorted_pids), _SQL_CHUNK_SIZE):
                pid_chunk = sorted_pids[idx : idx + _SQL_CHUNK_SIZE]
                await session.execute(
                    delete(AnalyticsSummaryModel).where(
                        AnalyticsSummaryModel.scope_type == "project",
                        AnalyticsSummaryModel.scope_id.in_(pid_chunk),
                        or_(
                            AnalyticsSummaryModel.period_start.is_(None),
                            AnalyticsSummaryModel.period_start.in_(dates),
                        ),
                    ),
                )
        if board_ids:
            sorted_bids = sorted(board_ids)
            for idx in range(0, len(sorted_bids), _SQL_CHUNK_SIZE):
                bid_chunk = sorted_bids[idx : idx + _SQL_CHUNK_SIZE]
                await session.execute(
                    delete(AnalyticsSummaryModel).where(
                        AnalyticsSummaryModel.scope_type == "board",
                        AnalyticsSummaryModel.scope_id.in_(bid_chunk),
                        or_(
                            AnalyticsSummaryModel.period_start.is_(None),
                            AnalyticsSummaryModel.period_start.in_(dates),
                        ),
                    ),
                )
        if task_ids:
            sorted_tids = sorted(task_ids)
            for idx in range(0, len(sorted_tids), _SQL_CHUNK_SIZE):
                tid_chunk = sorted_tids[idx : idx + _SQL_CHUNK_SIZE]
                await session.execute(
                    delete(AnalyticsSummaryModel).where(
                        AnalyticsSummaryModel.scope_type == "system",
                        AnalyticsSummaryModel.scope_id.in_(tid_chunk),
                        AnalyticsSummaryModel.period_start == _TASK_STATE_MARKER_DATE,
                        AnalyticsSummaryModel.period_end == _TASK_STATE_MARKER_DATE,
                    ),
                )

        for snap in saved_rows:
            session.add(
                AnalyticsSummaryModel(
                    scope_type=snap.scope_type,
                    scope_id=snap.scope_id,
                    metric_key=snap.metric_key,
                    metric_value=snap.metric_value,
                    period_start=snap.period_start,
                    period_end=snap.period_end,
                    calculated_at=snap.calculated_at,
                ),
            )
        await session.flush()

    async def _refresh_existing_all_time_summaries(
        self,
        session: AsyncSession,
        *,
        summary_repo: AnalyticsSummaryRepository,
        scopes: set[tuple[ScopeType, int]],
        calculated_at: dt.datetime,
    ) -> None:
        for scope_type, scope_id in sorted(scopes):
            existing_all_time = await summary_repo.get_summary(
                scope_type=scope_type,
                scope_id=scope_id,
                period_start=None,
                period_end=None,
            )
            stale_ids = [
                row.id for row in existing_all_time if _is_summary_counter_key(row.metric_key)
            ]
            if not stale_ids:
                continue

            await session.execute(
                delete(AnalyticsSummaryModel).where(AnalyticsSummaryModel.id.in_(stale_ids)),
            )

            stmt = (
                select(
                    AnalyticsSummaryModel.metric_key,
                    func.sum(AnalyticsSummaryModel.metric_value),
                )
                .where(
                    AnalyticsSummaryModel.scope_type == scope_type,
                    AnalyticsSummaryModel.scope_id == scope_id,
                    AnalyticsSummaryModel.period_start.is_not(None),
                    AnalyticsSummaryModel.period_end.is_not(None),
                    AnalyticsSummaryModel.period_start.notin_(_MARKER_DATES),
                )
                .group_by(AnalyticsSummaryModel.metric_key)
            )
            rows = (await session.execute(stmt)).all()
            totals: dict[str, Decimal] = {
                str(key): Decimal(str(val))
                for key, val in rows
                if val is not None and _is_summary_counter_key(str(key))
            }
            if not totals:
                continue

            for key in list(totals.keys()):
                if key in _NON_NEGATIVE_SUMMARY_KEYS or key.startswith("actions."):
                    totals[key] = max(totals[key], Decimal("0"))

            if scope_type in ("project", "board", "system"):
                total_tasks = int(totals.get("total_tasks", Decimal("0")))
                completed_tasks = int(totals.get("completed_tasks", Decimal("0")))
                if "total_tasks" in totals or "completed_tasks" in totals:
                    totals["conversion_rate"] = _compute_conversion_rate(
                        total_tasks,
                        completed_tasks,
                    )

                lifetime_sum = totals.get("task_lifetime_seconds_sum", Decimal("0"))
                lifetime_cnt = totals.get("task_lifetime_tasks_count", Decimal("0"))
                if lifetime_cnt > 0:
                    avg_val = round(float(lifetime_sum) / float(lifetime_cnt), 2)
                    totals["avg_task_lifetime_seconds"] = Decimal(f"{avg_val:.2f}")
                else:
                    totals.pop("avg_task_lifetime_seconds", None)
            else:
                totals.pop("conversion_rate", None)
                totals.pop("avg_task_lifetime_seconds", None)

            for metric_key, metric_value in sorted(totals.items()):
                await summary_repo.upsert_summary(
                    scope_type=scope_type,
                    scope_id=scope_id,
                    metric_key=metric_key,
                    metric_value=metric_value,
                    period_start=None,
                    period_end=None,
                    calculated_at=calculated_at,
                    commit=False,
                )

    async def _build_full_month_tracked_tasks(
        self,
        session: AsyncSession,
        *,
        project_id: int,
        month_end: dt.date,
        final_columns_cache: dict[tuple[str, int], frozenset[int]],
        project_final_columns: dict[int, set[int]],
        batch_size: int,
        token: str | None,
    ) -> list[_TrackedKtuTask]:
        month_tasks: dict[tuple[int, int], _TrackedKtuTask] = {}
        last_dt: dt.datetime | None = None
        last_id: int | None = None
        while True:
            batch = await self._fetch_action_batch(
                session,
                project_id=project_id,
                period_start=None,
                period_end=month_end,
                last_created_at=last_dt,
                last_id=last_id,
                batch_size=batch_size,
            )
            if not batch:
                break
            for row in batch:
                payload = action_log_to_payload(row)
                raw_meta = payload.get("metadata")
                metadata: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {}
                task_id = _extract_int(payload, "task_id", "taskId", metadata=metadata)
                if task_id is None and row.entity_type.strip().lower() == "task":
                    task_id = row.entity_id
                if row.action_type in _DWELL_MOVED_EVENTS:
                    await self._enrich_move_final_flags(
                        payload=payload,
                        metadata=metadata,
                        row=row,
                        final_columns_cache=final_columns_cache,
                        project_final_columns=project_final_columns,
                        token=token,
                    )
                self._update_tracked_ktu_task(
                    action_type=row.action_type,
                    payload=payload,
                    metadata=metadata,
                    task_id=task_id,
                    row=row,
                    tracked_tasks=month_tasks,
                )
            last_dt = batch[-1].created_at
            last_id = batch[-1].id
        return list(month_tasks.values())

    async def _recalculate_ktu(
        self,
        *,
        session: AsyncSession,
        ktu_calc: KtuCalculator,
        discovered_project_periods: dict[tuple[int, dt.date, dt.date], dt.datetime],
        discovered_projects: set[int],
        tracked_tasks: dict[tuple[int, int], _TrackedKtuTask],
        final_columns_cache: dict[tuple[str, int], frozenset[int]],
        project_final_columns: dict[int, set[int]],
        period_start: dt.date | None,
        period_end: dt.date | None,
        batch_size: int,
        token: str | None,
        fallback_calc_dt: dt.datetime,
    ) -> None:
        targets: dict[tuple[int, dt.date, dt.date], dt.datetime] = dict(discovered_project_periods)
        if (
            not targets
            and discovered_projects
            and (period_start is not None or period_end is not None or self._php_client is not None)
        ):
            p_start, p_end = resolve_ktu_period(period_start, period_end)
            for pid in discovered_projects:
                targets[(pid, p_start, p_end)] = fallback_calc_dt

        for (pid, p_start, p_end), calc_dt in sorted(targets.items()):
            calculated_via_php = False
            if self._php_client is not None:
                try:
                    await ktu_calc.calculate_for_project(
                        pid,
                        period_start=p_start,
                        period_end=p_end,
                        token=token,
                        persist=True,
                        auto_commit=False,
                        calculated_at=calc_dt,
                    )
                    calculated_via_php = True
                except PHPClientError as exc:
                    logger.warning(
                        "Falling back to action_log KTU calculation for project=%d: %s",
                        pid,
                        exc,
                    )

            if not calculated_via_php:
                is_partial_month = (period_start is not None and period_start > p_start) or (
                    period_end is not None and period_end < p_end
                )
                if is_partial_month:
                    tracked_list = await self._build_full_month_tracked_tasks(
                        session,
                        project_id=pid,
                        month_end=p_end,
                        final_columns_cache=final_columns_cache,
                        project_final_columns=project_final_columns,
                        batch_size=batch_size,
                        token=token,
                    )
                else:
                    tracked_list = [
                        task for (task_pid, _tid), task in tracked_tasks.items() if task_pid == pid
                    ]
                final_ids = set(project_final_columns.get(pid, ())) | set(
                    final_columns_cache.get(("project", pid), ()),
                )
                project_tasks = [
                    task.to_ktu_dict(known_final_column_ids=final_ids) for task in tracked_list
                ]
                if any(t.get("columnId") == _SYNTHETIC_FINAL_COLUMN_ID for t in project_tasks):
                    final_ids.add(_SYNTHETIC_FINAL_COLUMN_ID)
                await ktu_calc.calculate_from_tasks(
                    project_id=pid,
                    tasks=project_tasks,
                    final_column_ids=final_ids,
                    period_start=p_start,
                    period_end=p_end,
                    persist=True,
                    auto_commit=False,
                    calculated_at=calc_dt,
                )

    async def _count_derived_records(
        self,
        session: AsyncSession,
        *,
        project_id: int | None,
        board_ids: set[int],
        period_start: dt.date | None,
        period_end: dt.date | None,
    ) -> tuple[int, int, int, int]:
        dwell_filters: list[ColumnElement[bool]] = []
        if project_id is not None:
            dwell_filters.append(TaskDwellTimeModel.project_id == project_id)
        if period_start is not None:
            dwell_filters.append(
                TaskDwellTimeModel.entered_at >= dt.datetime.combine(period_start, dt.time.min),
            )
        if period_end is not None:
            next_day = dt.datetime.combine(period_end + dt.timedelta(days=1), dt.time.min)
            dwell_filters.append(TaskDwellTimeModel.entered_at < next_day)
        dwell_count = int(
            (await session.scalar(select(func.count(TaskDwellTimeModel.id)).where(*dwell_filters)))
            or 0,
        )

        load_filters: list[ColumnElement[bool]] = []
        if project_id is not None:
            load_filters.append(UserTaskLoadModel.project_id == project_id)
        if period_start is not None:
            load_filters.append(UserTaskLoadModel.date >= period_start)
        if period_end is not None:
            load_filters.append(UserTaskLoadModel.date <= period_end)
        task_load_count = int(
            (await session.scalar(select(func.count(UserTaskLoadModel.id)).where(*load_filters)))
            or 0,
        )

        ktu_filters: list[ColumnElement[bool]] = []
        if project_id is not None:
            ktu_filters.append(KtuRecordModel.project_id == project_id)
        if period_start is not None:
            ktu_filters.append(KtuRecordModel.period_end >= period_start)
        if period_end is not None:
            ktu_filters.append(KtuRecordModel.period_start <= period_end)
        ktu_count = int(
            (await session.scalar(select(func.count(KtuRecordModel.id)).where(*ktu_filters))) or 0,
        )

        summary_filters: list[ColumnElement[bool]] = [
            or_(
                AnalyticsSummaryModel.period_start.is_(None),
                AnalyticsSummaryModel.period_start.notin_(_MARKER_DATES),
            ),
        ]
        if project_id is not None:
            scope_conds: list[ColumnElement[bool]] = [
                and_(
                    AnalyticsSummaryModel.scope_type == "project",
                    AnalyticsSummaryModel.scope_id == project_id,
                ),
            ]
            if board_ids:
                scope_conds.append(
                    and_(
                        AnalyticsSummaryModel.scope_type == "board",
                        AnalyticsSummaryModel.scope_id.in_(sorted(board_ids)),
                    ),
                )
            summary_filters.append(or_(*scope_conds))
        if period_start is not None:
            summary_filters.append(
                or_(
                    AnalyticsSummaryModel.period_start.is_(None),
                    AnalyticsSummaryModel.period_start >= period_start,
                ),
            )
        if period_end is not None:
            summary_filters.append(
                or_(
                    AnalyticsSummaryModel.period_end.is_(None),
                    AnalyticsSummaryModel.period_end <= period_end,
                ),
            )
        summary_count = int(
            (
                await session.scalar(
                    select(func.count(AnalyticsSummaryModel.id)).where(*summary_filters),
                )
            )
            or 0,
        )
        return dwell_count, task_load_count, ktu_count, summary_count

    async def _invalidate_redis_cache(
        self,
        *,
        is_full_rebuild: bool,
        project_id: int | None,
        board_ids: set[int],
        user_ids: set[int],
        company_ids: set[int],
    ) -> int:
        if self._redis_client is None:
            return 0

        patterns: list[str] = []
        if is_full_rebuild or project_id is None:
            patterns.extend(_STATIC_CACHE_PATTERNS)
        else:
            patterns.append(f"analytics:summary:project:{project_id}:*")
            patterns.append("analytics:summary:system:*")
            for bid in sorted(board_ids):
                patterns.append(f"analytics:summary:board:{bid}:*")
            for uid in sorted(user_ids):
                patterns.append(f"analytics:summary:user:{uid}:*")
            for cid in sorted(company_ids):
                patterns.append(f"analytics:summary:company:{cid}:*")
            patterns.extend(_PROJECT_CACHE_PATTERNS)

        deleted = 0
        for pattern in patterns:
            try:
                deleted += await self._redis_client.invalidate_by_pattern(pattern)
            except (RedisUnavailableError, RedisError) as exc:
                logger.warning("Failed to invalidate Redis cache pattern '%s': %s", pattern, exc)
                break
        return deleted
