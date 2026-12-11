from __future__ import annotations

import datetime as dt
import hashlib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.db import (
    ActionLogModel,
    AnalyticsSummaryModel,
    TaskDwellTimeModel,
    UserTaskLoadModel,
)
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
    "BoardSummaryDto",
    "CompanyMemberComparisonDto",
    "CompanySummaryDto",
    "ProjectSummaryDto",
    "SummaryCalculator",
    "SystemSummaryDto",
    "UserSummaryDto",
    "build_summary_cache_key",
]

_SUMMARY_DEDUP_MARKER_DATE = dt.date(1970, 1, 2)
_TASK_LOAD_DEDUP_MARKER_DATE = dt.date(1970, 1, 1)

_CREATED_EVENTS: frozenset[str] = frozenset(
    {"TaskCreatedEvent", "task.created", "task_created"},
)
_ASSIGNED_EVENTS: frozenset[str] = frozenset(
    {
        "TaskAssignedEvent",
        "TaskReassignedEvent",
        "task.assigned",
        "task_assigned",
        "task.reassigned",
        "task_reassigned",
        "task_assignee_changed",
    },
)
_MOVED_EVENTS: frozenset[str] = frozenset(
    {"TaskMovedToColumnEvent", "task.moved", "task_moved"},
)
_COMPLETED_EVENTS: frozenset[str] = frozenset(
    {"TaskCompletedEvent", "task.completed", "task_completed"},
)
_REOPENED_EVENTS: frozenset[str] = frozenset(
    {"TaskReopenedEvent", "task.reopened", "task_reopened"},
)
_DELETED_EVENTS: frozenset[str] = frozenset(
    {"TaskDeletedEvent", "task.deleted", "task_deleted", "task_soft_deleted"},
)
_RESTORED_EVENTS: frozenset[str] = frozenset(
    {"TaskRestoredEvent", "task.restored", "task_restored"},
)
_REBUILD_EVENTS: frozenset[str] = frozenset(
    {"rebuild_requested", "analytics.rebuild_requested"},
)

_ACTION_PREFIX = "actions."
_SIGNED_TASK_COUNTER_KEYS: frozenset[str] = frozenset(
    {"total_tasks", "active_tasks", "completed_tasks"},
)
_AVG_SUMMARY_METRIC_KEYS: frozenset[str] = frozenset(
    {"avg_task_lifetime_seconds", "avg_dwell_seconds"},
)
_SUMMARY_SNAPSHOT_SENTINEL_KEYS: frozenset[str] = frozenset(
    {
        "total_actions",
        "total_tasks",
        "active_tasks",
        "completed_tasks",
        "conversion_rate",
    },
)
_METRIC_ACTIVE_PROJECTS = "active_projects_count"
_METRIC_ACCESSIBLE_BOARDS = "accessible_boards_count"
_METRIC_COMPANIES_COUNT = "companies_count"
_PREFIX_PROJECT_MEMBER = "project_membership."
_PREFIX_PROJECT_BOARDS = "project_boards."
_PREFIX_COMPANY_MEMBER = "company_membership."
_PREFIX_COMPANY_ROLE = "company_role."


def build_summary_cache_key(
    scope_type: ScopeType,
    scope_id: int = 0,
    period_start: dt.date | None = None,
    period_end: dt.date | None = None,
) -> str:
    start_part = period_start.isoformat() if period_start is not None else "all"
    end_part = period_end.isoformat() if period_end is not None else "all"
    return f"analytics:summary:{scope_type}:{scope_id}:{start_part}:{end_part}"


def _build_scope_cache_pattern(scope_type: ScopeType, scope_id: int) -> str:
    return f"analytics:summary:{scope_type}:{scope_id}:*"


def _parse_optional_date(value: Any) -> dt.date | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    if isinstance(value, str) and value.strip():
        return dt.date.fromisoformat(value.strip()[:10])
    raise ValueError(f"Invalid date value: {value!r}")


def _validate_period(period_start: dt.date | None, period_end: dt.date | None) -> None:
    if period_start is not None and period_end is not None and period_start > period_end:
        raise ValueError("period_start cannot be greater than period_end")


def _compute_conversion_rate(total_tasks: int, completed_tasks: int) -> float:
    if total_tasks <= 0 or completed_tasks <= 0:
        return 0.0
    rate = (completed_tasks / total_tasks) * 100.0
    return round(min(max(rate, 0.0), 100.0), 2)


def _normalize_datetime(value: dt.datetime | dt.date | str | int | float | None) -> dt.datetime:
    if value is None:
        return dt.datetime.now(dt.UTC).replace(tzinfo=None, microsecond=0)
    if isinstance(value, dt.datetime):
        if value.tzinfo is not None:
            value = value.astimezone(dt.UTC).replace(tzinfo=None)
        return value.replace(microsecond=0)
    if isinstance(value, dt.date):
        return dt.datetime(value.year, value.month, value.day)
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


def _extract_int_from_mapping(source: Mapping[str, Any], *keys: str) -> int | None:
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
    sources: tuple[Mapping[str, Any], ...] = (
        (payload, metadata) if metadata is not None else (payload,)
    )
    for key in keys:
        for source in sources:
            value = _extract_int_from_mapping(source, key)
            if value is not None:
                return value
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
            if isinstance(value, int) and value in (0, 1):
                return bool(value)
            if isinstance(value, str):
                lowered = value.strip().lower()
                if lowered in {"true", "1", "yes"}:
                    return True
                if lowered in {"false", "0", "no"}:
                    return False
    return None


def _extract_str(
    payload: Mapping[str, Any],
    *keys: str,
    metadata: Mapping[str, Any] | None = None,
) -> str | None:
    sources: tuple[Mapping[str, Any], ...] = (
        (payload, metadata) if metadata is not None else (payload,)
    )
    for key in keys:
        for source in sources:
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _extract_event_timestamp(
    payload: Mapping[str, Any],
    *,
    metadata: Mapping[str, Any] | None = None,
) -> dt.datetime:
    timestamp_keys = (
        "occurred_at",
        "occurredAt",
        "moved_at",
        "movedAt",
        "deleted_at",
        "deletedAt",
        "restored_at",
        "restoredAt",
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


def _extract_event_id(
    payload: Mapping[str, Any],
    metadata: Mapping[str, Any] | None = None,
) -> str | None:
    return _extract_str(
        payload,
        "event_id",
        "eventId",
        "message_id",
        "messageId",
        "dedup_key",
        "dedupKey",
        metadata=metadata,
    )


def _summary_dedup_key_and_bucket(event_id: str) -> tuple[str, int]:
    digest = hashlib.sha256(event_id.encode("utf-8")).hexdigest()
    bucket_id = (int(digest[:8], 16) & 0x7FFFFFFF) or 1
    return f"summary.event.{digest[:32]}", bucket_id


def _build_datetime_period_filters(
    column: Any,
    period_start: dt.date | None,
    period_end: dt.date | None,
) -> list[ColumnElement[bool]]:
    filters: list[ColumnElement[bool]] = []
    if period_start is not None:
        filters.append(column >= dt.datetime.combine(period_start, dt.time.min))
    if period_end is not None:
        next_day = dt.datetime.combine(period_end + dt.timedelta(days=1), dt.time.min)
        filters.append(column < next_day)
    return filters


def _extract_actions_from_metrics(metrics: Mapping[str, float]) -> dict[str, int]:
    result: dict[str, int] = {}
    for key, value in sorted(metrics.items()):
        if key.startswith(_ACTION_PREFIX):
            action_name = key[len(_ACTION_PREFIX) :]
            if action_name:
                result[action_name] = max(int(round(value)), 0)
    return result


def _resolve_active_tasks(total_tasks: int, raw_active: int, completed_tasks: int) -> int:
    if total_tasks <= 0:
        return max(raw_active, 0)
    upper_bound = max(total_tasks - completed_tasks, 0)
    return max(min(raw_active, upper_bound), 0)


def _persist_counter_value(
    metrics: Mapping[str, float],
    metric_key: str,
    clamped_value: int,
    period_start: dt.date | None,
    period_end: dt.date | None,
) -> Decimal:
    if (
        period_start is not None
        and period_end is not None
        and period_start == period_end
        and metric_key in metrics
        and metrics[metric_key] < 0
    ):
        return Decimal(int(round(metrics[metric_key])))
    return Decimal(clamped_value)


@dataclass(frozen=True)
class UserSummaryDto:
    user_id: int
    total_actions: int
    actions_by_type: dict[str, int]
    total_tasks: int
    active_tasks: int
    completed_tasks: int
    avg_total_tasks: float
    avg_active_tasks: float
    avg_completed_tasks: float
    active_projects_count: int
    accessible_boards_count: int
    companies_count: int
    role_distribution: dict[str, int]
    avg_ktu: float | None
    ktu_projects_count: int
    ktu_by_project: dict[int, float] = field(default_factory=dict)
    period_start: dt.date | None = None
    period_end: dt.date | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "total_actions": self.total_actions,
            "actions_by_type": dict(self.actions_by_type),
            "total_tasks": self.total_tasks,
            "active_tasks": self.active_tasks,
            "completed_tasks": self.completed_tasks,
            "avg_total_tasks": self.avg_total_tasks,
            "avg_active_tasks": self.avg_active_tasks,
            "avg_completed_tasks": self.avg_completed_tasks,
            "active_projects_count": self.active_projects_count,
            "accessible_boards_count": self.accessible_boards_count,
            "companies_count": self.companies_count,
            "role_distribution": dict(self.role_distribution),
            "avg_ktu": self.avg_ktu,
            "ktu_projects_count": self.ktu_projects_count,
            "ktu_by_project": {str(k): v for k, v in self.ktu_by_project.items()},
            "period_start": self.period_start.isoformat() if self.period_start else None,
            "period_end": self.period_end.isoformat() if self.period_end else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> UserSummaryDto:
        raw_ktu = data.get("ktu_by_project") or {}
        return cls(
            user_id=int(data["user_id"]),
            total_actions=int(data["total_actions"]),
            actions_by_type={
                str(k): int(v) for k, v in (data.get("actions_by_type") or {}).items()
            },
            total_tasks=int(data["total_tasks"]),
            active_tasks=int(data["active_tasks"]),
            completed_tasks=int(data["completed_tasks"]),
            avg_total_tasks=float(data["avg_total_tasks"]),
            avg_active_tasks=float(data["avg_active_tasks"]),
            avg_completed_tasks=float(data["avg_completed_tasks"]),
            active_projects_count=int(data["active_projects_count"]),
            accessible_boards_count=int(data["accessible_boards_count"]),
            companies_count=int(data["companies_count"]),
            role_distribution={
                str(k): int(v) for k, v in (data.get("role_distribution") or {}).items()
            },
            avg_ktu=float(data["avg_ktu"]) if data.get("avg_ktu") is not None else None,
            ktu_projects_count=int(data["ktu_projects_count"]),
            ktu_by_project={int(k): float(v) for k, v in raw_ktu.items()},
            period_start=_parse_optional_date(data.get("period_start")),
            period_end=_parse_optional_date(data.get("period_end")),
        )


@dataclass(frozen=True)
class ProjectSummaryDto:
    project_id: int
    total_tasks: int
    active_tasks: int
    completed_tasks: int
    conversion_rate: float
    avg_task_lifetime_seconds: float | None
    total_actions: int
    actions_by_type: dict[str, int]
    period_start: dt.date | None = None
    period_end: dt.date | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "total_tasks": self.total_tasks,
            "active_tasks": self.active_tasks,
            "completed_tasks": self.completed_tasks,
            "conversion_rate": self.conversion_rate,
            "avg_task_lifetime_seconds": self.avg_task_lifetime_seconds,
            "total_actions": self.total_actions,
            "actions_by_type": dict(self.actions_by_type),
            "period_start": self.period_start.isoformat() if self.period_start else None,
            "period_end": self.period_end.isoformat() if self.period_end else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProjectSummaryDto:
        raw_lifetime = data.get("avg_task_lifetime_seconds")
        return cls(
            project_id=int(data["project_id"]),
            total_tasks=int(data["total_tasks"]),
            active_tasks=int(data["active_tasks"]),
            completed_tasks=int(data["completed_tasks"]),
            conversion_rate=float(data["conversion_rate"]),
            avg_task_lifetime_seconds=float(raw_lifetime) if raw_lifetime is not None else None,
            total_actions=int(data["total_actions"]),
            actions_by_type={
                str(k): int(v) for k, v in (data.get("actions_by_type") or {}).items()
            },
            period_start=_parse_optional_date(data.get("period_start")),
            period_end=_parse_optional_date(data.get("period_end")),
        )


@dataclass(frozen=True)
class BoardSummaryDto:
    board_id: int
    total_tasks: int
    active_tasks: int
    completed_tasks: int
    conversion_rate: float
    avg_task_lifetime_seconds: float | None
    total_actions: int
    actions_by_type: dict[str, int]
    period_start: dt.date | None = None
    period_end: dt.date | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "board_id": self.board_id,
            "total_tasks": self.total_tasks,
            "active_tasks": self.active_tasks,
            "completed_tasks": self.completed_tasks,
            "conversion_rate": self.conversion_rate,
            "avg_task_lifetime_seconds": self.avg_task_lifetime_seconds,
            "total_actions": self.total_actions,
            "actions_by_type": dict(self.actions_by_type),
            "period_start": self.period_start.isoformat() if self.period_start else None,
            "period_end": self.period_end.isoformat() if self.period_end else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BoardSummaryDto:
        raw_lifetime = data.get("avg_task_lifetime_seconds")
        return cls(
            board_id=int(data["board_id"]),
            total_tasks=int(data["total_tasks"]),
            active_tasks=int(data["active_tasks"]),
            completed_tasks=int(data["completed_tasks"]),
            conversion_rate=float(data["conversion_rate"]),
            avg_task_lifetime_seconds=float(raw_lifetime) if raw_lifetime is not None else None,
            total_actions=int(data["total_actions"]),
            actions_by_type={
                str(k): int(v) for k, v in (data.get("actions_by_type") or {}).items()
            },
            period_start=_parse_optional_date(data.get("period_start")),
            period_end=_parse_optional_date(data.get("period_end")),
        )


@dataclass(frozen=True)
class CompanyMemberComparisonDto:
    user_id: int
    total_actions: int
    actions_by_type: dict[str, int]
    avg_total_tasks: float
    avg_active_tasks: float
    avg_completed_tasks: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "total_actions": self.total_actions,
            "actions_by_type": dict(self.actions_by_type),
            "avg_total_tasks": self.avg_total_tasks,
            "avg_active_tasks": self.avg_active_tasks,
            "avg_completed_tasks": self.avg_completed_tasks,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CompanyMemberComparisonDto:
        return cls(
            user_id=int(data["user_id"]),
            total_actions=int(data["total_actions"]),
            actions_by_type={
                str(k): int(v) for k, v in (data.get("actions_by_type") or {}).items()
            },
            avg_total_tasks=float(data["avg_total_tasks"]),
            avg_active_tasks=float(data["avg_active_tasks"]),
            avg_completed_tasks=float(data["avg_completed_tasks"]),
        )


@dataclass(frozen=True)
class CompanySummaryDto:
    company_id: int
    total_tasks: int
    active_tasks: int
    completed_tasks: int
    total_actions: int
    actions_by_type: dict[str, int]
    active_members_count: int
    members_comparison: list[CompanyMemberComparisonDto]
    period_start: dt.date | None = None
    period_end: dt.date | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "company_id": self.company_id,
            "total_tasks": self.total_tasks,
            "active_tasks": self.active_tasks,
            "completed_tasks": self.completed_tasks,
            "total_actions": self.total_actions,
            "actions_by_type": dict(self.actions_by_type),
            "active_members_count": self.active_members_count,
            "members_comparison": [member.to_dict() for member in self.members_comparison],
            "period_start": self.period_start.isoformat() if self.period_start else None,
            "period_end": self.period_end.isoformat() if self.period_end else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CompanySummaryDto:
        return cls(
            company_id=int(data["company_id"]),
            total_tasks=int(data["total_tasks"]),
            active_tasks=int(data["active_tasks"]),
            completed_tasks=int(data["completed_tasks"]),
            total_actions=int(data["total_actions"]),
            actions_by_type={
                str(k): int(v) for k, v in (data.get("actions_by_type") or {}).items()
            },
            active_members_count=int(data["active_members_count"]),
            members_comparison=[
                CompanyMemberComparisonDto.from_dict(item)
                for item in (data.get("members_comparison") or [])
            ],
            period_start=_parse_optional_date(data.get("period_start")),
            period_end=_parse_optional_date(data.get("period_end")),
        )


@dataclass(frozen=True)
class SystemSummaryDto:
    total_actions: int
    actions_by_type: dict[str, int]
    total_tasks: int
    active_tasks: int
    completed_tasks: int
    conversion_rate: float
    active_users: int
    active_projects: int
    active_companies: int
    avg_dwell_seconds: float | None
    avg_task_lifetime_seconds: float | None
    period_start: dt.date | None = None
    period_end: dt.date | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_actions": self.total_actions,
            "actions_by_type": dict(self.actions_by_type),
            "total_tasks": self.total_tasks,
            "active_tasks": self.active_tasks,
            "completed_tasks": self.completed_tasks,
            "conversion_rate": self.conversion_rate,
            "active_users": self.active_users,
            "active_projects": self.active_projects,
            "active_companies": self.active_companies,
            "avg_dwell_seconds": self.avg_dwell_seconds,
            "avg_task_lifetime_seconds": self.avg_task_lifetime_seconds,
            "period_start": self.period_start.isoformat() if self.period_start else None,
            "period_end": self.period_end.isoformat() if self.period_end else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SystemSummaryDto:
        raw_dwell = data.get("avg_dwell_seconds")
        raw_lifetime = data.get("avg_task_lifetime_seconds")
        return cls(
            total_actions=int(data["total_actions"]),
            actions_by_type={
                str(k): int(v) for k, v in (data.get("actions_by_type") or {}).items()
            },
            total_tasks=int(data["total_tasks"]),
            active_tasks=int(data["active_tasks"]),
            completed_tasks=int(data["completed_tasks"]),
            conversion_rate=float(data["conversion_rate"]),
            active_users=int(data["active_users"]),
            active_projects=int(data["active_projects"]),
            active_companies=int(data["active_companies"]),
            avg_dwell_seconds=float(raw_dwell) if raw_dwell is not None else None,
            avg_task_lifetime_seconds=float(raw_lifetime) if raw_lifetime is not None else None,
            period_start=_parse_optional_date(data.get("period_start")),
            period_end=_parse_optional_date(data.get("period_end")),
        )


SummaryDto = (
    UserSummaryDto | ProjectSummaryDto | BoardSummaryDto | CompanySummaryDto | SystemSummaryDto
)


class SummaryCalculator:
    def __init__(
        self,
        summary_repository: AnalyticsSummaryRepository,
        *,
        action_log_repository: ActionLogRepository | None = None,
        dwell_time_repository: TaskDwellTimeRepository | None = None,
        task_load_repository: UserTaskLoadRepository | None = None,
        ktu_repository: KtuRepository | None = None,
        redis_client: RedisClient | None = None,
        cache_ttl: int | None = None,
        final_column_ids: Collection[int] | None = None,
    ) -> None:
        self._summary_repository = summary_repository
        self._action_log_repository = action_log_repository
        self._dwell_time_repository = dwell_time_repository
        self._task_load_repository = task_load_repository
        self._ktu_repository = ktu_repository
        self._redis_client = redis_client
        self._cache_ttl = cache_ttl
        self._final_column_ids: frozenset[int] = (
            frozenset(final_column_ids) if final_column_ids is not None else frozenset()
        )

    def _get_async_session(self) -> AsyncSession | None:
        session = getattr(self._summary_repository, "_session", None)
        if isinstance(session, AsyncSession):
            return session
        return None

    async def _upsert_summary(
        self,
        *,
        scope_type: ScopeType,
        scope_id: int,
        metric_key: str,
        metric_value: Decimal,
        period_start: dt.date | None,
        period_end: dt.date | None,
        calculated_at: dt.datetime,
    ) -> None:
        if isinstance(self._summary_repository, AnalyticsSummaryRepository):
            await self._summary_repository.upsert_summary(
                scope_type=scope_type,
                scope_id=scope_id,
                metric_key=metric_key,
                metric_value=metric_value,
                period_start=period_start,
                period_end=period_end,
                calculated_at=calculated_at,
                commit=False,
            )
            return
        await self._summary_repository.upsert_summary(
            scope_type=scope_type,
            scope_id=scope_id,
            metric_key=metric_key,
            metric_value=metric_value,
            period_start=period_start,
            period_end=period_end,
            calculated_at=calculated_at,
        )

    async def _cache_get(self, key: str) -> dict[str, Any] | None:
        if self._redis_client is None:
            return None
        try:
            cached = await self._redis_client.get_cache(key)
        except RedisUnavailableError:
            return None
        if isinstance(cached, dict):
            return cached
        return None

    async def _cache_set(self, key: str, value: dict[str, Any]) -> None:
        if self._redis_client is None:
            return
        try:
            await self._redis_client.set_cache(key, value, ttl=self._cache_ttl)
        except RedisUnavailableError:
            return

    async def invalidate_scope_cache(self, scope_type: ScopeType, scope_id: int = 0) -> int:
        if self._redis_client is None:
            return 0
        try:
            return await self._redis_client.invalidate_by_pattern(
                _build_scope_cache_pattern(scope_type, scope_id)
            )
        except RedisUnavailableError:
            return 0

    async def _is_event_processed(self, event_id: str) -> bool:
        metric_key, bucket_id = _summary_dedup_key_and_bucket(event_id)
        rows = await self._summary_repository.get_summary(
            scope_type="system",
            scope_id=bucket_id,
            period_start=_SUMMARY_DEDUP_MARKER_DATE,
            period_end=_SUMMARY_DEDUP_MARKER_DATE,
        )
        return any(row.metric_key == metric_key for row in rows)

    async def _mark_event_processed(self, event_id: str, occurred_at: dt.datetime) -> None:
        metric_key, bucket_id = _summary_dedup_key_and_bucket(event_id)
        await self._upsert_summary(
            scope_type="system",
            scope_id=bucket_id,
            metric_key=metric_key,
            metric_value=Decimal("1"),
            period_start=_SUMMARY_DEDUP_MARKER_DATE,
            period_end=_SUMMARY_DEDUP_MARKER_DATE,
            calculated_at=occurred_at,
        )

    async def _load_aggregated_summary_metrics(
        self,
        *,
        scope_type: ScopeType,
        scope_id: int,
        period_start: dt.date | None,
        period_end: dt.date | None,
    ) -> dict[str, float]:
        session = self._get_async_session()
        if session is None:
            rows = await self._summary_repository.get_summary(
                scope_type=scope_type,
                scope_id=scope_id,
                period_start=period_start,
                period_end=period_end,
            )
            return {row.metric_key: float(row.metric_value) for row in rows}

        def _rows_to_metrics(rows: Sequence[Any]) -> dict[str, float]:
            result: dict[str, float] = {}
            for key, sum_val, avg_val in rows:
                metric_key = str(key)
                chosen = avg_val if metric_key in _AVG_SUMMARY_METRIC_KEYS else sum_val
                if chosen is not None:
                    result[metric_key] = float(chosen)
            return result

        if period_start is not None and period_end is not None and period_start == period_end:
            rows = await self._summary_repository.get_summary(
                scope_type=scope_type,
                scope_id=scope_id,
                period_start=period_start,
                period_end=period_end,
            )
            return {row.metric_key: float(row.metric_value) for row in rows}

        daily_filters: list[ColumnElement[bool]] = [
            AnalyticsSummaryModel.scope_type == scope_type,
            AnalyticsSummaryModel.scope_id == scope_id,
            AnalyticsSummaryModel.period_start.is_not(None),
            AnalyticsSummaryModel.period_end.is_not(None),
            AnalyticsSummaryModel.period_start == AnalyticsSummaryModel.period_end,
            AnalyticsSummaryModel.period_start != _SUMMARY_DEDUP_MARKER_DATE,
            AnalyticsSummaryModel.period_start != _TASK_LOAD_DEDUP_MARKER_DATE,
        ]
        if period_start is not None:
            daily_filters.append(AnalyticsSummaryModel.period_start >= period_start)
        if period_end is not None:
            daily_filters.append(AnalyticsSummaryModel.period_end <= period_end)

        daily_stmt = (
            select(
                AnalyticsSummaryModel.metric_key,
                func.sum(AnalyticsSummaryModel.metric_value),
                func.avg(AnalyticsSummaryModel.metric_value),
            )
            .where(*daily_filters)
            .group_by(AnalyticsSummaryModel.metric_key)
        )
        daily_rows: Sequence[Any] = (await session.execute(daily_stmt)).all()
        if daily_rows:
            return _rows_to_metrics(daily_rows)

        exact_rows = await self._summary_repository.get_summary(
            scope_type=scope_type,
            scope_id=scope_id,
            period_start=period_start,
            period_end=period_end,
        )
        return {row.metric_key: float(row.metric_value) for row in exact_rows}

    async def _compute_avg_task_lifetime_seconds(
        self,
        *,
        project_id: int | None = None,
        board_id: int | None = None,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
    ) -> float | None:
        session = self._get_async_session()
        if session is None:
            return None

        filters: list[ColumnElement[bool]] = [
            TaskDwellTimeModel.dwell_seconds.is_not(None),
            *_build_datetime_period_filters(
                TaskDwellTimeModel.entered_at, period_start, period_end
            ),
        ]
        if project_id is not None:
            filters.append(TaskDwellTimeModel.project_id == project_id)
        if board_id is not None:
            filters.append(TaskDwellTimeModel.board_id == board_id)

        per_task_subq = (
            select(
                TaskDwellTimeModel.task_id.label("task_id"),
                func.sum(TaskDwellTimeModel.dwell_seconds).label("task_lifetime"),
            )
            .where(*filters)
            .group_by(TaskDwellTimeModel.task_id)
            .subquery()
        )
        raw_avg = await session.scalar(select(func.avg(per_task_subq.c.task_lifetime)))
        return round(float(raw_avg), 2) if raw_avg is not None else None

    async def _compute_avg_dwell_seconds(
        self,
        *,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
    ) -> float | None:
        session = self._get_async_session()
        if session is None:
            return None

        filters: list[ColumnElement[bool]] = [
            TaskDwellTimeModel.dwell_seconds.is_not(None),
            *_build_datetime_period_filters(
                TaskDwellTimeModel.entered_at, period_start, period_end
            ),
        ]
        raw_avg = await session.scalar(
            select(func.avg(TaskDwellTimeModel.dwell_seconds)).where(*filters)
        )
        return round(float(raw_avg), 2) if raw_avg is not None else None

    async def _resolve_actions(
        self,
        *,
        metrics: Mapping[str, float],
        user_id: int | None = None,
        company_id: int | None = None,
        project_id: int | None = None,
        board_id: int | None = None,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
    ) -> tuple[int, dict[str, int]]:
        actions_by_type: dict[str, int] = {}
        if self._action_log_repository is not None:
            actions_by_type = await self._action_log_repository.count_by_action_type(
                user_id=user_id,
                company_id=company_id,
                project_id=project_id,
                board_id=board_id,
                period_start=period_start,
                period_end=period_end,
            )
        if actions_by_type:
            return sum(actions_by_type.values()), dict(sorted(actions_by_type.items()))

        from_metrics = _extract_actions_from_metrics(metrics)
        total = max(int(round(metrics.get("total_actions", 0.0))), sum(from_metrics.values()))
        return total, from_metrics

    def _compute_event_deltas(
        self,
        raw_event: str,
        payload: Mapping[str, Any],
        metadata: Mapping[str, Any] | None,
    ) -> dict[str, Decimal]:
        deltas: dict[str, Decimal] = {
            "total_actions": Decimal("1"),
            f"{_ACTION_PREFIX}{raw_event}": Decimal("1"),
        }
        is_completed = bool(
            _extract_bool(
                payload,
                "is_completed",
                "isCompleted",
                "was_completed",
                "wasCompleted",
                "is_final",
                "isFinal",
                metadata=metadata,
            )
        )

        if raw_event in _CREATED_EVENTS:
            deltas["total_tasks"] = Decimal("1")
            if is_completed:
                deltas["completed_tasks"] = Decimal("1")
            else:
                deltas["active_tasks"] = Decimal("1")
        elif raw_event in _COMPLETED_EVENTS:
            deltas["completed_tasks"] = Decimal("1")
            deltas["active_tasks"] = Decimal("-1")
        elif raw_event in _REOPENED_EVENTS:
            deltas["active_tasks"] = Decimal("1")
            deltas["completed_tasks"] = Decimal("-1")
        elif raw_event in _DELETED_EVENTS:
            deltas["total_tasks"] = Decimal("-1")
            if is_completed:
                deltas["completed_tasks"] = Decimal("-1")
            else:
                deltas["active_tasks"] = Decimal("-1")
        elif raw_event in _RESTORED_EVENTS:
            deltas["total_tasks"] = Decimal("1")
            if is_completed:
                deltas["completed_tasks"] = Decimal("1")
            else:
                deltas["active_tasks"] = Decimal("1")
        elif raw_event in _MOVED_EVENTS:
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
            was_final = _extract_bool(
                payload,
                "was_final",
                "wasFinal",
                "old_column_is_final",
                "oldColumnIsFinal",
                "from_final",
                "fromFinal",
                metadata=metadata,
            )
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
            resolved_was_final = (
                was_final
                if was_final is not None
                else (old_col in self._final_column_ids if old_col is not None else False)
            )
            resolved_is_final = (
                is_final
                if is_final is not None
                else (new_col in self._final_column_ids if new_col is not None else False)
            )
            if resolved_was_final != resolved_is_final:
                if resolved_is_final:
                    deltas["completed_tasks"] = Decimal("1")
                    deltas["active_tasks"] = Decimal("-1")
                else:
                    deltas["active_tasks"] = Decimal("1")
                    deltas["completed_tasks"] = Decimal("-1")

        return deltas

    async def _refresh_existing_all_time_summary(
        self,
        *,
        scope_type: ScopeType,
        scope_id: int,
        event_dt: dt.datetime,
        deltas: Mapping[str, Decimal],
    ) -> None:
        if self._get_async_session() is None:
            return

        all_time_rows = await self._summary_repository.get_summary(
            scope_type=scope_type,
            scope_id=scope_id,
            period_start=None,
            period_end=None,
        )
        existing_keys = {row.metric_key for row in all_time_rows}
        has_summary_snapshot = any(
            key in _SUMMARY_SNAPSHOT_SENTINEL_KEYS or key.startswith(_ACTION_PREFIX)
            for key in existing_keys
        )
        if not has_summary_snapshot:
            return

        daily_metrics = await self._load_aggregated_summary_metrics(
            scope_type=scope_type,
            scope_id=scope_id,
            period_start=None,
            period_end=None,
        )
        total_tasks = max(int(round(daily_metrics.get("total_tasks", 0.0))), 0)
        completed_tasks = max(int(round(daily_metrics.get("completed_tasks", 0.0))), 0)
        active_tasks = _resolve_active_tasks(
            total_tasks,
            max(int(round(daily_metrics.get("active_tasks", 0.0))), 0),
            completed_tasks,
        )
        total_actions = max(int(round(daily_metrics.get("total_actions", 0.0))), 0)

        updates: dict[str, Decimal] = {
            "total_actions": Decimal(total_actions),
            "total_tasks": Decimal(total_tasks),
            "active_tasks": Decimal(active_tasks),
            "completed_tasks": Decimal(completed_tasks),
        }
        for key in deltas:
            if key.startswith(_ACTION_PREFIX):
                updates[key] = Decimal(max(int(round(daily_metrics.get(key, 0.0))), 0))

        if scope_type in ("project", "board", "system"):
            conversion = _compute_conversion_rate(total_tasks, completed_tasks)
            updates["conversion_rate"] = Decimal(f"{conversion:.2f}")
            avg_lifetime = await self._compute_avg_task_lifetime_seconds(
                project_id=scope_id if scope_type == "project" else None,
                board_id=scope_id if scope_type == "board" else None,
            )
            if avg_lifetime is not None:
                updates["avg_task_lifetime_seconds"] = Decimal(f"{avg_lifetime:.2f}")

        for metric_key, metric_value in updates.items():
            await self._upsert_summary(
                scope_type=scope_type,
                scope_id=scope_id,
                metric_key=metric_key,
                metric_value=metric_value,
                period_start=None,
                period_end=None,
                calculated_at=event_dt,
            )

    async def _apply_scope_deltas(
        self,
        *,
        scope_type: ScopeType,
        scope_id: int,
        event_date: dt.date,
        event_dt: dt.datetime,
        deltas: Mapping[str, Decimal],
    ) -> None:
        existing_rows = await self._summary_repository.get_summary(
            scope_type=scope_type,
            scope_id=scope_id,
            period_start=event_date,
            period_end=event_date,
        )
        existing_by_key = {row.metric_key: Decimal(row.metric_value) for row in existing_rows}

        for metric_key, delta in deltas.items():
            raw_value = existing_by_key.get(metric_key, Decimal("0")) + delta
            new_value = (
                raw_value
                if metric_key in _SIGNED_TASK_COUNTER_KEYS
                else max(raw_value, Decimal("0"))
            )
            existing_by_key[metric_key] = new_value
            await self._upsert_summary(
                scope_type=scope_type,
                scope_id=scope_id,
                metric_key=metric_key,
                metric_value=new_value,
                period_start=event_date,
                period_end=event_date,
                calculated_at=event_dt,
            )

        if scope_type in ("project", "board", "system"):
            total_tasks = max(int(existing_by_key.get("total_tasks", Decimal("0"))), 0)
            completed_tasks = max(int(existing_by_key.get("completed_tasks", Decimal("0"))), 0)
            conversion = _compute_conversion_rate(total_tasks, completed_tasks)
            await self._upsert_summary(
                scope_type=scope_type,
                scope_id=scope_id,
                metric_key="conversion_rate",
                metric_value=Decimal(f"{conversion:.2f}"),
                period_start=event_date,
                period_end=event_date,
                calculated_at=event_dt,
            )

            avg_lifetime = await self._compute_avg_task_lifetime_seconds(
                project_id=scope_id if scope_type == "project" else None,
                board_id=scope_id if scope_type == "board" else None,
                period_start=event_date,
                period_end=event_date,
            )
            if avg_lifetime is not None:
                await self._upsert_summary(
                    scope_type=scope_type,
                    scope_id=scope_id,
                    metric_key="avg_task_lifetime_seconds",
                    metric_value=Decimal(f"{avg_lifetime:.2f}"),
                    period_start=event_date,
                    period_end=event_date,
                    calculated_at=event_dt,
                )

        await self._refresh_existing_all_time_summary(
            scope_type=scope_type,
            scope_id=scope_id,
            event_dt=event_dt,
            deltas=deltas,
        )

    async def _handle_rebuild_event(
        self,
        payload: Mapping[str, Any],
        *,
        metadata: Mapping[str, Any] | None,
        event_date: dt.date,
    ) -> list[tuple[ScopeType, int, dt.date]]:
        period_start = _parse_optional_date(
            payload.get("period_start") or payload.get("periodStart")
        )
        period_end = _parse_optional_date(payload.get("period_end") or payload.get("periodEnd"))
        _validate_period(period_start, period_end)

        affected: list[tuple[ScopeType, int, dt.date]] = [("system", 0, event_date)]
        await self.calculate_system_summary(
            period_start=period_start,
            period_end=period_end,
            use_cache=False,
            persist=True,
        )

        company_id = _extract_int(payload, "company_id", "companyId", metadata=metadata)
        project_id = _extract_int(payload, "project_id", "projectId", metadata=metadata)
        board_id = _extract_int(payload, "board_id", "boardId", metadata=metadata)
        user_id = _extract_int(
            payload,
            "user_id",
            "userId",
            "assignee_id",
            "assigneeId",
            metadata=metadata,
        )

        if company_id is not None:
            affected.append(("company", company_id, event_date))
            await self.calculate_company_summary(
                company_id,
                period_start=period_start,
                period_end=period_end,
                use_cache=False,
                persist=True,
            )
        if project_id is not None:
            affected.append(("project", project_id, event_date))
            await self.calculate_project_summary(
                project_id,
                period_start=period_start,
                period_end=period_end,
                use_cache=False,
                persist=True,
            )
        if board_id is not None:
            affected.append(("board", board_id, event_date))
            await self.calculate_board_summary(
                board_id,
                period_start=period_start,
                period_end=period_end,
                use_cache=False,
                persist=True,
            )
        if user_id is not None:
            affected.append(("user", user_id, event_date))
            await self.calculate_user_summary(
                user_id,
                period_start=period_start,
                period_end=period_end,
                use_cache=False,
                persist=True,
            )

        return affected

    async def _handle_event_in_transaction(
        self,
        payload: Mapping[str, Any],
        *,
        event_id: str | None,
        metadata: Mapping[str, Any] | None,
    ) -> list[tuple[ScopeType, int, dt.date]]:
        raw_event = payload.get("event_type") or payload.get("action_type") or payload.get("event")
        if not isinstance(raw_event, str) or not raw_event.strip():
            raise ValueError("Missing required field: event_type")
        raw_event = raw_event.strip()

        if event_id is not None and await self._is_event_processed(event_id):
            return []

        event_dt = _extract_event_timestamp(payload, metadata=metadata)
        event_date = event_dt.date()

        if raw_event in _REBUILD_EVENTS:
            rebuilt_affected = await self._handle_rebuild_event(
                payload,
                metadata=metadata,
                event_date=event_date,
            )
            if event_id is not None:
                await self._mark_event_processed(event_id, event_dt)
            return rebuilt_affected

        company_id = _extract_int(payload, "company_id", "companyId", metadata=metadata)
        project_id = _extract_int(payload, "project_id", "projectId", metadata=metadata)
        board_id = _extract_int(payload, "board_id", "boardId", metadata=metadata)
        user_id = _extract_int(
            payload,
            "user_id",
            "userId",
            "assignee_id",
            "assigneeId",
            metadata=metadata,
        )

        deltas = self._compute_event_deltas(raw_event, payload, metadata)
        scopes: list[tuple[ScopeType, int]] = [("system", 0)]
        if company_id is not None:
            scopes.append(("company", company_id))
        if project_id is not None:
            scopes.append(("project", project_id))
        if board_id is not None:
            scopes.append(("board", board_id))

        affected: list[tuple[ScopeType, int, dt.date]] = []

        if raw_event in _ASSIGNED_EVENTS:
            old_uid = _extract_int(
                payload,
                "old_assignee_id",
                "oldAssigneeId",
                "previous_assignee_id",
                "previousAssigneeId",
                "old_user_id",
                "oldUserId",
                metadata=metadata,
            )
            new_uid = _extract_int(
                payload,
                "new_assignee_id",
                "newAssigneeId",
                "assignee_id",
                "assigneeId",
                metadata=metadata,
            )
            is_completed = bool(
                _extract_bool(
                    payload,
                    "is_completed",
                    "isCompleted",
                    "was_completed",
                    "wasCompleted",
                    metadata=metadata,
                )
            )

            for scope_type, scope_id in scopes:
                await self._apply_scope_deltas(
                    scope_type=scope_type,
                    scope_id=scope_id,
                    event_date=event_date,
                    event_dt=event_dt,
                    deltas=deltas,
                )
                affected.append((scope_type, scope_id, event_date))

            handled_users: set[int] = set()
            if old_uid is not None and old_uid != new_uid:
                old_deltas = dict(deltas)
                old_deltas["total_tasks"] = Decimal("-1")
                if is_completed:
                    old_deltas["completed_tasks"] = Decimal("-1")
                else:
                    old_deltas["active_tasks"] = Decimal("-1")
                await self._apply_scope_deltas(
                    scope_type="user",
                    scope_id=old_uid,
                    event_date=event_date,
                    event_dt=event_dt,
                    deltas=old_deltas,
                )
                affected.append(("user", old_uid, event_date))
                handled_users.add(old_uid)

            if new_uid is not None and new_uid != old_uid:
                new_deltas = dict(deltas)
                new_deltas["total_tasks"] = Decimal("1")
                if is_completed:
                    new_deltas["completed_tasks"] = Decimal("1")
                else:
                    new_deltas["active_tasks"] = Decimal("1")
                await self._apply_scope_deltas(
                    scope_type="user",
                    scope_id=new_uid,
                    event_date=event_date,
                    event_dt=event_dt,
                    deltas=new_deltas,
                )
                affected.append(("user", new_uid, event_date))
                handled_users.add(new_uid)

            if user_id is not None and user_id not in handled_users:
                await self._apply_scope_deltas(
                    scope_type="user",
                    scope_id=user_id,
                    event_date=event_date,
                    event_dt=event_dt,
                    deltas=deltas,
                )
                affected.append(("user", user_id, event_date))
        else:
            if user_id is not None:
                scopes.append(("user", user_id))
            for scope_type, scope_id in scopes:
                await self._apply_scope_deltas(
                    scope_type=scope_type,
                    scope_id=scope_id,
                    event_date=event_date,
                    event_dt=event_dt,
                    deltas=deltas,
                )
                affected.append((scope_type, scope_id, event_date))

        if event_id is not None:
            await self._mark_event_processed(event_id, event_dt)

        return affected

    async def handle_event(
        self,
        payload: Mapping[str, Any],
        *,
        refresh_cache: bool = True,
    ) -> list[tuple[ScopeType, int, dt.date]]:
        raw_metadata = payload.get("metadata")
        metadata: Mapping[str, Any] | None = (
            raw_metadata if isinstance(raw_metadata, Mapping) else None
        )
        event_id = _extract_event_id(payload, metadata=metadata)

        session = self._get_async_session()
        if session is not None:
            async with session.begin_nested():
                affected = await self._handle_event_in_transaction(
                    payload,
                    event_id=event_id,
                    metadata=metadata,
                )
        else:
            affected = await self._handle_event_in_transaction(
                payload,
                event_id=event_id,
                metadata=metadata,
            )

        if refresh_cache and affected:
            await self.refresh_cached_scopes(affected)
        return affected

    async def refresh_cached_scopes(
        self,
        scopes: Sequence[tuple[ScopeType, int, dt.date]],
    ) -> None:
        if self._redis_client is None or not scopes:
            return

        unique_scopes: dict[tuple[ScopeType, int], set[dt.date]] = {}
        for scope_type, scope_id, event_date in scopes:
            unique_scopes.setdefault((scope_type, scope_id), set()).add(event_date)

        for (scope_type, scope_id), dates in unique_scopes.items():
            await self.invalidate_scope_cache(scope_type, scope_id)
            await self.get_summary(
                scope_type,
                scope_id,
                period_start=None,
                period_end=None,
                use_cache=False,
                persist=False,
            )
            for event_date in sorted(dates):
                await self.get_summary(
                    scope_type,
                    scope_id,
                    period_start=event_date,
                    period_end=event_date,
                    use_cache=False,
                    persist=False,
                )

    async def calculate_user_summary(
        self,
        user_id: int,
        *,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
        use_cache: bool = True,
        persist: bool = False,
    ) -> UserSummaryDto:
        _validate_period(period_start, period_end)
        cache_key = build_summary_cache_key("user", user_id, period_start, period_end)
        if use_cache and not persist:
            cached = await self._cache_get(cache_key)
            if cached is not None:
                return UserSummaryDto.from_dict(cached)

        metrics = await self._load_aggregated_summary_metrics(
            scope_type="user",
            scope_id=user_id,
            period_start=period_start,
            period_end=period_end,
        )
        total_actions, actions_by_type = await self._resolve_actions(
            metrics=metrics,
            user_id=user_id,
            period_start=period_start,
            period_end=period_end,
        )

        total_tasks = max(int(round(metrics.get("total_tasks", 0.0))), 0)
        completed_tasks = max(int(round(metrics.get("completed_tasks", 0.0))), 0)
        active_tasks = _resolve_active_tasks(
            total_tasks,
            max(int(round(metrics.get("active_tasks", 0.0))), 0),
            completed_tasks,
        )
        avg_total_tasks = float(total_tasks)
        avg_active_tasks = float(active_tasks)
        avg_completed_tasks = float(completed_tasks)

        if self._task_load_repository is not None:
            dynamics = await self._task_load_repository.get_dynamics(
                user_id=user_id,
                project_id=None,
                period_start=period_start,
                period_end=period_end,
            )
            avg_load = await self._task_load_repository.get_average_load(
                user_id=user_id,
                project_id=None,
                period_start=period_start,
                period_end=period_end,
            )
            if dynamics:
                latest = dynamics[-1]
                total_tasks = latest.total_tasks
                active_tasks = latest.active_tasks
                completed_tasks = latest.completed_tasks
            if avg_load.days_count > 0:
                avg_total_tasks = round(avg_load.avg_total_tasks, 2)
                avg_active_tasks = round(avg_load.avg_active_tasks, 2)
                avg_completed_tasks = round(avg_load.avg_completed_tasks, 2)

        all_time_rows = await self._summary_repository.get_summary(
            scope_type="user",
            scope_id=user_id,
            period_start=None,
            period_end=None,
        )
        all_time_map = {row.metric_key: int(row.metric_value) for row in all_time_rows}

        has_project_markers = any(k.startswith(_PREFIX_PROJECT_MEMBER) for k in all_time_map)
        if has_project_markers:
            active_project_ids = [
                int(k[len(_PREFIX_PROJECT_MEMBER) :])
                for k, v in all_time_map.items()
                if k.startswith(_PREFIX_PROJECT_MEMBER)
                and v > 0
                and k[len(_PREFIX_PROJECT_MEMBER) :].isdigit()
            ]
            active_projects_count = len(active_project_ids)
            accessible_boards_count = sum(
                max(all_time_map.get(f"{_PREFIX_PROJECT_BOARDS}{pid}", 0), 0)
                for pid in active_project_ids
            )
        else:
            active_projects_count = max(all_time_map.get(_METRIC_ACTIVE_PROJECTS, 0), 0)
            accessible_boards_count = max(all_time_map.get(_METRIC_ACCESSIBLE_BOARDS, 0), 0)

        has_company_markers = any(k.startswith(_PREFIX_COMPANY_MEMBER) for k in all_time_map)
        role_distribution: dict[str, int] = {}
        if has_company_markers:
            company_roles: dict[int, str] = {}
            for key, value in all_time_map.items():
                if not key.startswith(_PREFIX_COMPANY_MEMBER) or value <= 0:
                    continue
                rest = key[len(_PREFIX_COMPANY_MEMBER) :]
                parts = rest.split(".", 1)
                if len(parts) == 2 and parts[0].isdigit() and parts[1]:
                    company_roles[int(parts[0])] = parts[1]
            companies_count = len(company_roles)
            for role in company_roles.values():
                role_distribution[role] = role_distribution.get(role, 0) + 1
            role_distribution = dict(sorted(role_distribution.items()))
        else:
            companies_count = max(all_time_map.get(_METRIC_COMPANIES_COUNT, 0), 0)
            role_distribution = {
                key[len(_PREFIX_COMPANY_ROLE) :]: value
                for key, value in sorted(all_time_map.items())
                if key.startswith(_PREFIX_COMPANY_ROLE) and value > 0
            }

        ktu_by_project: dict[int, float] = {}
        avg_ktu: float | None = None
        if self._ktu_repository is not None:
            ktu_rows = await self._ktu_repository.get_by_user(
                user_id=user_id,
                period_start=period_start,
                period_end=period_end,
            )
            if ktu_rows:
                for row in sorted(ktu_rows, key=lambda r: (r.period_end, r.calculated_at)):
                    ktu_by_project[row.project_id] = round(float(row.ktu_value), 2)
                avg_ktu = round(
                    sum(float(row.ktu_value) for row in ktu_rows) / len(ktu_rows),
                    2,
                )

        dto = UserSummaryDto(
            user_id=user_id,
            total_actions=total_actions,
            actions_by_type=actions_by_type,
            total_tasks=total_tasks,
            active_tasks=active_tasks,
            completed_tasks=completed_tasks,
            avg_total_tasks=round(avg_total_tasks, 2),
            avg_active_tasks=round(avg_active_tasks, 2),
            avg_completed_tasks=round(avg_completed_tasks, 2),
            active_projects_count=active_projects_count,
            accessible_boards_count=accessible_boards_count,
            companies_count=companies_count,
            role_distribution=role_distribution,
            avg_ktu=avg_ktu,
            ktu_projects_count=len(ktu_by_project),
            ktu_by_project=dict(sorted(ktu_by_project.items())),
            period_start=period_start,
            period_end=period_end,
        )

        if persist:
            now = _normalize_datetime(None)
            persist_metrics: dict[str, Decimal] = {
                "total_actions": Decimal(dto.total_actions),
                "total_tasks": _persist_counter_value(
                    metrics, "total_tasks", dto.total_tasks, period_start, period_end
                ),
                "active_tasks": _persist_counter_value(
                    metrics, "active_tasks", dto.active_tasks, period_start, period_end
                ),
                "completed_tasks": _persist_counter_value(
                    metrics, "completed_tasks", dto.completed_tasks, period_start, period_end
                ),
                "avg_total_tasks": Decimal(f"{dto.avg_total_tasks:.2f}"),
                "avg_active_tasks": Decimal(f"{dto.avg_active_tasks:.2f}"),
                "avg_completed_tasks": Decimal(f"{dto.avg_completed_tasks:.2f}"),
                "ktu_projects_count": Decimal(dto.ktu_projects_count),
            }
            if dto.avg_ktu is not None:
                persist_metrics["avg_ktu"] = Decimal(f"{dto.avg_ktu:.2f}")
            for action_type, count in dto.actions_by_type.items():
                persist_metrics[f"{_ACTION_PREFIX}{action_type}"] = Decimal(count)
            for metric_key, metric_value in persist_metrics.items():
                await self._upsert_summary(
                    scope_type="user",
                    scope_id=user_id,
                    metric_key=metric_key,
                    metric_value=metric_value,
                    period_start=period_start,
                    period_end=period_end,
                    calculated_at=now,
                )

        await self._cache_set(cache_key, dto.to_dict())
        return dto

    async def calculate_project_summary(
        self,
        project_id: int,
        *,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
        use_cache: bool = True,
        persist: bool = False,
    ) -> ProjectSummaryDto:
        _validate_period(period_start, period_end)
        cache_key = build_summary_cache_key("project", project_id, period_start, period_end)
        if use_cache and not persist:
            cached = await self._cache_get(cache_key)
            if cached is not None:
                return ProjectSummaryDto.from_dict(cached)

        metrics = await self._load_aggregated_summary_metrics(
            scope_type="project",
            scope_id=project_id,
            period_start=period_start,
            period_end=period_end,
        )
        total_actions, actions_by_type = await self._resolve_actions(
            metrics=metrics,
            project_id=project_id,
            period_start=period_start,
            period_end=period_end,
        )

        total_tasks = max(int(round(metrics.get("total_tasks", 0.0))), 0)
        completed_tasks = max(int(round(metrics.get("completed_tasks", 0.0))), 0)
        active_tasks = _resolve_active_tasks(
            total_tasks,
            max(int(round(metrics.get("active_tasks", 0.0))), 0),
            completed_tasks,
        )
        conversion_rate = _compute_conversion_rate(total_tasks, completed_tasks)

        avg_lifetime = await self._compute_avg_task_lifetime_seconds(
            project_id=project_id,
            period_start=period_start,
            period_end=period_end,
        )
        if avg_lifetime is None and "avg_task_lifetime_seconds" in metrics:
            avg_lifetime = round(metrics["avg_task_lifetime_seconds"], 2)

        dto = ProjectSummaryDto(
            project_id=project_id,
            total_tasks=total_tasks,
            active_tasks=active_tasks,
            completed_tasks=completed_tasks,
            conversion_rate=conversion_rate,
            avg_task_lifetime_seconds=avg_lifetime,
            total_actions=total_actions,
            actions_by_type=actions_by_type,
            period_start=period_start,
            period_end=period_end,
        )

        if persist:
            now = _normalize_datetime(None)
            persist_metrics: dict[str, Decimal] = {
                "total_actions": Decimal(dto.total_actions),
                "total_tasks": _persist_counter_value(
                    metrics, "total_tasks", dto.total_tasks, period_start, period_end
                ),
                "active_tasks": _persist_counter_value(
                    metrics, "active_tasks", dto.active_tasks, period_start, period_end
                ),
                "completed_tasks": _persist_counter_value(
                    metrics, "completed_tasks", dto.completed_tasks, period_start, period_end
                ),
                "conversion_rate": Decimal(f"{dto.conversion_rate:.2f}"),
            }
            if dto.avg_task_lifetime_seconds is not None:
                persist_metrics["avg_task_lifetime_seconds"] = Decimal(
                    f"{dto.avg_task_lifetime_seconds:.2f}"
                )
            for action_type, count in dto.actions_by_type.items():
                persist_metrics[f"{_ACTION_PREFIX}{action_type}"] = Decimal(count)
            for metric_key, metric_value in persist_metrics.items():
                await self._upsert_summary(
                    scope_type="project",
                    scope_id=project_id,
                    metric_key=metric_key,
                    metric_value=metric_value,
                    period_start=period_start,
                    period_end=period_end,
                    calculated_at=now,
                )

        await self._cache_set(cache_key, dto.to_dict())
        return dto

    async def calculate_board_summary(
        self,
        board_id: int,
        *,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
        use_cache: bool = True,
        persist: bool = False,
    ) -> BoardSummaryDto:
        _validate_period(period_start, period_end)
        cache_key = build_summary_cache_key("board", board_id, period_start, period_end)
        if use_cache and not persist:
            cached = await self._cache_get(cache_key)
            if cached is not None:
                return BoardSummaryDto.from_dict(cached)

        metrics = await self._load_aggregated_summary_metrics(
            scope_type="board",
            scope_id=board_id,
            period_start=period_start,
            period_end=period_end,
        )
        total_actions, actions_by_type = await self._resolve_actions(
            metrics=metrics,
            board_id=board_id,
            period_start=period_start,
            period_end=period_end,
        )

        total_tasks = max(int(round(metrics.get("total_tasks", 0.0))), 0)
        completed_tasks = max(int(round(metrics.get("completed_tasks", 0.0))), 0)
        active_tasks = _resolve_active_tasks(
            total_tasks,
            max(int(round(metrics.get("active_tasks", 0.0))), 0),
            completed_tasks,
        )
        conversion_rate = _compute_conversion_rate(total_tasks, completed_tasks)

        avg_lifetime = await self._compute_avg_task_lifetime_seconds(
            board_id=board_id,
            period_start=period_start,
            period_end=period_end,
        )
        if avg_lifetime is None and "avg_task_lifetime_seconds" in metrics:
            avg_lifetime = round(metrics["avg_task_lifetime_seconds"], 2)

        dto = BoardSummaryDto(
            board_id=board_id,
            total_tasks=total_tasks,
            active_tasks=active_tasks,
            completed_tasks=completed_tasks,
            conversion_rate=conversion_rate,
            avg_task_lifetime_seconds=avg_lifetime,
            total_actions=total_actions,
            actions_by_type=actions_by_type,
            period_start=period_start,
            period_end=period_end,
        )

        if persist:
            now = _normalize_datetime(None)
            persist_metrics: dict[str, Decimal] = {
                "total_actions": Decimal(dto.total_actions),
                "total_tasks": _persist_counter_value(
                    metrics, "total_tasks", dto.total_tasks, period_start, period_end
                ),
                "active_tasks": _persist_counter_value(
                    metrics, "active_tasks", dto.active_tasks, period_start, period_end
                ),
                "completed_tasks": _persist_counter_value(
                    metrics, "completed_tasks", dto.completed_tasks, period_start, period_end
                ),
                "conversion_rate": Decimal(f"{dto.conversion_rate:.2f}"),
            }
            if dto.avg_task_lifetime_seconds is not None:
                persist_metrics["avg_task_lifetime_seconds"] = Decimal(
                    f"{dto.avg_task_lifetime_seconds:.2f}"
                )
            for action_type, count in dto.actions_by_type.items():
                persist_metrics[f"{_ACTION_PREFIX}{action_type}"] = Decimal(count)
            for metric_key, metric_value in persist_metrics.items():
                await self._upsert_summary(
                    scope_type="board",
                    scope_id=board_id,
                    metric_key=metric_key,
                    metric_value=metric_value,
                    period_start=period_start,
                    period_end=period_end,
                    calculated_at=now,
                )

        await self._cache_set(cache_key, dto.to_dict())
        return dto

    async def _build_company_members_comparison(
        self,
        *,
        company_id: int,
        period_start: dt.date | None,
        period_end: dt.date | None,
    ) -> list[CompanyMemberComparisonDto]:
        session = self._get_async_session()
        if session is None:
            return []

        action_filters: list[ColumnElement[bool]] = [
            ActionLogModel.company_id == company_id,
            *_build_datetime_period_filters(ActionLogModel.created_at, period_start, period_end),
        ]
        action_stmt = (
            select(
                ActionLogModel.user_id,
                ActionLogModel.action_type,
                func.count(ActionLogModel.id),
            )
            .where(*action_filters)
            .group_by(ActionLogModel.user_id, ActionLogModel.action_type)
        )
        action_rows = (await session.execute(action_stmt)).all()

        actions_by_user: dict[int, dict[str, int]] = {}
        for row_uid, action_type, count in action_rows:
            uid = int(row_uid)
            actions_by_user.setdefault(uid, {})[str(action_type)] = int(count)

        membership_prefix = f"{_PREFIX_COMPANY_MEMBER}{company_id}."
        membership_stmt = select(AnalyticsSummaryModel.scope_id).where(
            AnalyticsSummaryModel.scope_type == "user",
            AnalyticsSummaryModel.period_start.is_(None),
            AnalyticsSummaryModel.period_end.is_(None),
            AnalyticsSummaryModel.metric_key.like(f"{membership_prefix}%"),
            AnalyticsSummaryModel.metric_value > 0,
        )
        member_ids_from_summary = {
            int(uid) for uid in (await session.scalars(membership_stmt)).all()
        }
        all_user_ids = sorted(set(actions_by_user.keys()) | member_ids_from_summary)
        if not all_user_ids:
            return []

        load_filters: list[ColumnElement[bool]] = [
            UserTaskLoadModel.user_id.in_(all_user_ids),
            UserTaskLoadModel.project_id.is_(None),
        ]
        if period_start is not None:
            load_filters.append(UserTaskLoadModel.date >= period_start)
        if period_end is not None:
            load_filters.append(UserTaskLoadModel.date <= period_end)

        load_stmt = (
            select(
                UserTaskLoadModel.user_id,
                func.avg(UserTaskLoadModel.total_tasks),
                func.avg(UserTaskLoadModel.active_tasks),
                func.avg(UserTaskLoadModel.completed_tasks),
            )
            .where(*load_filters)
            .group_by(UserTaskLoadModel.user_id)
        )
        load_rows: Sequence[Any] = (await session.execute(load_stmt)).all()
        load_by_user: dict[int, tuple[float, float, float]] = {
            int(uid): (
                round(float(avg_t), 2) if avg_t is not None else 0.0,
                round(float(avg_a), 2) if avg_a is not None else 0.0,
                round(float(avg_c), 2) if avg_c is not None else 0.0,
            )
            for uid, avg_t, avg_a, avg_c in load_rows
        }

        items: list[CompanyMemberComparisonDto] = []
        for uid in all_user_ids:
            user_actions = dict(sorted(actions_by_user.get(uid, {}).items()))
            avg_t, avg_a, avg_c = load_by_user.get(uid, (0.0, 0.0, 0.0))
            items.append(
                CompanyMemberComparisonDto(
                    user_id=uid,
                    total_actions=sum(user_actions.values()),
                    actions_by_type=user_actions,
                    avg_total_tasks=avg_t,
                    avg_active_tasks=avg_a,
                    avg_completed_tasks=avg_c,
                )
            )
        items.sort(key=lambda item: (-item.total_actions, item.user_id))
        return items

    async def calculate_company_summary(
        self,
        company_id: int,
        *,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
        use_cache: bool = True,
        persist: bool = False,
    ) -> CompanySummaryDto:
        _validate_period(period_start, period_end)
        cache_key = build_summary_cache_key("company", company_id, period_start, period_end)
        if use_cache and not persist:
            cached = await self._cache_get(cache_key)
            if cached is not None:
                return CompanySummaryDto.from_dict(cached)

        metrics = await self._load_aggregated_summary_metrics(
            scope_type="company",
            scope_id=company_id,
            period_start=period_start,
            period_end=period_end,
        )
        total_actions, actions_by_type = await self._resolve_actions(
            metrics=metrics,
            company_id=company_id,
            period_start=period_start,
            period_end=period_end,
        )
        total_tasks = max(int(round(metrics.get("total_tasks", 0.0))), 0)
        completed_tasks = max(int(round(metrics.get("completed_tasks", 0.0))), 0)
        active_tasks = _resolve_active_tasks(
            total_tasks,
            max(int(round(metrics.get("active_tasks", 0.0))), 0),
            completed_tasks,
        )
        members_comparison = await self._build_company_members_comparison(
            company_id=company_id,
            period_start=period_start,
            period_end=period_end,
        )
        active_members_count = len(members_comparison) or int(
            round(metrics.get("active_members_count", 0.0))
        )

        dto = CompanySummaryDto(
            company_id=company_id,
            total_tasks=total_tasks,
            active_tasks=active_tasks,
            completed_tasks=completed_tasks,
            total_actions=total_actions,
            actions_by_type=actions_by_type,
            active_members_count=active_members_count,
            members_comparison=members_comparison,
            period_start=period_start,
            period_end=period_end,
        )

        if persist:
            now = _normalize_datetime(None)
            persist_metrics: dict[str, Decimal] = {
                "total_actions": Decimal(dto.total_actions),
                "total_tasks": _persist_counter_value(
                    metrics, "total_tasks", dto.total_tasks, period_start, period_end
                ),
                "active_tasks": _persist_counter_value(
                    metrics, "active_tasks", dto.active_tasks, period_start, period_end
                ),
                "completed_tasks": _persist_counter_value(
                    metrics, "completed_tasks", dto.completed_tasks, period_start, period_end
                ),
                "active_members_count": Decimal(dto.active_members_count),
            }
            for action_type, count in dto.actions_by_type.items():
                persist_metrics[f"{_ACTION_PREFIX}{action_type}"] = Decimal(count)
            for metric_key, metric_value in persist_metrics.items():
                await self._upsert_summary(
                    scope_type="company",
                    scope_id=company_id,
                    metric_key=metric_key,
                    metric_value=metric_value,
                    period_start=period_start,
                    period_end=period_end,
                    calculated_at=now,
                )

        await self._cache_set(cache_key, dto.to_dict())
        return dto

    async def calculate_system_summary(
        self,
        *,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
        use_cache: bool = True,
        persist: bool = False,
    ) -> SystemSummaryDto:
        _validate_period(period_start, period_end)
        cache_key = build_summary_cache_key("system", 0, period_start, period_end)
        if use_cache and not persist:
            cached = await self._cache_get(cache_key)
            if cached is not None:
                return SystemSummaryDto.from_dict(cached)

        metrics = await self._load_aggregated_summary_metrics(
            scope_type="system",
            scope_id=0,
            period_start=period_start,
            period_end=period_end,
        )
        total_actions, actions_by_type = await self._resolve_actions(
            metrics=metrics,
            period_start=period_start,
            period_end=period_end,
        )

        total_tasks = max(int(round(metrics.get("total_tasks", 0.0))), 0)
        completed_tasks = max(int(round(metrics.get("completed_tasks", 0.0))), 0)
        active_tasks = _resolve_active_tasks(
            total_tasks,
            max(int(round(metrics.get("active_tasks", 0.0))), 0),
            completed_tasks,
        )
        conversion_rate = _compute_conversion_rate(total_tasks, completed_tasks)

        active_users = int(round(metrics.get("active_users", 0.0)))
        active_projects = int(round(metrics.get("active_projects", 0.0)))
        active_companies = int(round(metrics.get("active_companies", 0.0)))

        session = self._get_async_session()
        if session is not None:
            action_filters = _build_datetime_period_filters(
                ActionLogModel.created_at,
                period_start,
                period_end,
            )
            distinct_stmt = select(
                func.count(func.distinct(ActionLogModel.user_id)),
                func.count(func.distinct(ActionLogModel.project_id)),
                func.count(func.distinct(ActionLogModel.company_id)),
            ).where(*action_filters)
            al_users, al_projects, al_companies = (await session.execute(distinct_stmt)).one()

            summary_period_filters: list[ColumnElement[bool]] = [
                AnalyticsSummaryModel.period_start.is_not(None),
                AnalyticsSummaryModel.period_end.is_not(None),
                AnalyticsSummaryModel.period_start == AnalyticsSummaryModel.period_end,
                AnalyticsSummaryModel.period_start != _SUMMARY_DEDUP_MARKER_DATE,
                AnalyticsSummaryModel.period_start != _TASK_LOAD_DEDUP_MARKER_DATE,
            ]
            if period_start is not None:
                summary_period_filters.append(AnalyticsSummaryModel.period_start >= period_start)
            if period_end is not None:
                summary_period_filters.append(AnalyticsSummaryModel.period_end <= period_end)

            async def _distinct_summary_scopes(scope: ScopeType) -> int:
                val = await session.scalar(
                    select(func.count(func.distinct(AnalyticsSummaryModel.scope_id))).where(
                        AnalyticsSummaryModel.scope_type == scope,
                        *summary_period_filters,
                    )
                )
                return int(val or 0)

            active_users = int(al_users or 0) or await _distinct_summary_scopes("user")
            active_projects = int(al_projects or 0) or await _distinct_summary_scopes("project")
            active_companies = int(al_companies or 0) or await _distinct_summary_scopes("company")

        avg_dwell = await self._compute_avg_dwell_seconds(
            period_start=period_start,
            period_end=period_end,
        )
        if avg_dwell is None and "avg_dwell_seconds" in metrics:
            avg_dwell = round(metrics["avg_dwell_seconds"], 2)

        avg_lifetime = await self._compute_avg_task_lifetime_seconds(
            period_start=period_start,
            period_end=period_end,
        )
        if avg_lifetime is None and "avg_task_lifetime_seconds" in metrics:
            avg_lifetime = round(metrics["avg_task_lifetime_seconds"], 2)

        dto = SystemSummaryDto(
            total_actions=total_actions,
            actions_by_type=actions_by_type,
            total_tasks=total_tasks,
            active_tasks=active_tasks,
            completed_tasks=completed_tasks,
            conversion_rate=conversion_rate,
            active_users=active_users,
            active_projects=active_projects,
            active_companies=active_companies,
            avg_dwell_seconds=avg_dwell,
            avg_task_lifetime_seconds=avg_lifetime,
            period_start=period_start,
            period_end=period_end,
        )

        if persist:
            now = _normalize_datetime(None)
            persist_metrics: dict[str, Decimal] = {
                "total_actions": Decimal(dto.total_actions),
                "total_tasks": _persist_counter_value(
                    metrics, "total_tasks", dto.total_tasks, period_start, period_end
                ),
                "active_tasks": _persist_counter_value(
                    metrics, "active_tasks", dto.active_tasks, period_start, period_end
                ),
                "completed_tasks": _persist_counter_value(
                    metrics, "completed_tasks", dto.completed_tasks, period_start, period_end
                ),
                "conversion_rate": Decimal(f"{dto.conversion_rate:.2f}"),
                "active_users": Decimal(dto.active_users),
                "active_projects": Decimal(dto.active_projects),
                "active_companies": Decimal(dto.active_companies),
            }
            if dto.avg_dwell_seconds is not None:
                persist_metrics["avg_dwell_seconds"] = Decimal(f"{dto.avg_dwell_seconds:.2f}")
            if dto.avg_task_lifetime_seconds is not None:
                persist_metrics["avg_task_lifetime_seconds"] = Decimal(
                    f"{dto.avg_task_lifetime_seconds:.2f}"
                )
            for action_type, count in dto.actions_by_type.items():
                persist_metrics[f"{_ACTION_PREFIX}{action_type}"] = Decimal(count)
            for metric_key, metric_value in persist_metrics.items():
                await self._upsert_summary(
                    scope_type="system",
                    scope_id=0,
                    metric_key=metric_key,
                    metric_value=metric_value,
                    period_start=period_start,
                    period_end=period_end,
                    calculated_at=now,
                )

        await self._cache_set(cache_key, dto.to_dict())
        return dto

    async def get_summary(
        self,
        scope_type: ScopeType,
        scope_id: int = 0,
        *,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
        use_cache: bool = True,
        persist: bool = False,
    ) -> SummaryDto:
        if scope_type == "user":
            return await self.calculate_user_summary(
                scope_id,
                period_start=period_start,
                period_end=period_end,
                use_cache=use_cache,
                persist=persist,
            )
        if scope_type == "project":
            return await self.calculate_project_summary(
                scope_id,
                period_start=period_start,
                period_end=period_end,
                use_cache=use_cache,
                persist=persist,
            )
        if scope_type == "board":
            return await self.calculate_board_summary(
                scope_id,
                period_start=period_start,
                period_end=period_end,
                use_cache=use_cache,
                persist=persist,
            )
        if scope_type == "company":
            return await self.calculate_company_summary(
                scope_id,
                period_start=period_start,
                period_end=period_end,
                use_cache=use_cache,
                persist=persist,
            )
        if scope_type == "system":
            return await self.calculate_system_summary(
                period_start=period_start,
                period_end=period_end,
                use_cache=use_cache,
                persist=persist,
            )
        raise ValueError(f"Unsupported scope_type: {scope_type}")
