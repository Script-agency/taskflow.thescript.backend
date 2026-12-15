from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import random
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.db import (
    ActionLogModel,
    AnalyticsSummaryModel,
    TaskDwellTimeModel,
    UserTaskLoadModel,
)
from app.infrastructure.php_client import PHPClient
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

_TASK_LOAD_DEDUP_MARKER_DATE = dt.date(1970, 1, 1)
_SUMMARY_DEDUP_MARKER_DATE = dt.date(1970, 1, 2)
_TASK_STATE_MARKER_DATE = dt.date(1970, 1, 3)

_MARKER_DATES: tuple[dt.date, ...] = (
    _TASK_LOAD_DEDUP_MARKER_DATE,
    _SUMMARY_DEDUP_MARKER_DATE,
    _TASK_STATE_MARKER_DATE,
)

_CREATED_EVENTS: frozenset[str] = frozenset(
    {"TaskCreated", "TaskCreatedEvent", "task.created", "task_created"},
)
_ASSIGNED_EVENTS: frozenset[str] = frozenset(
    {
        "TaskAssigned",
        "TaskReassigned",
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
    {"TaskMovedToColumn", "TaskMovedToColumnEvent", "task.moved", "task_moved"},
)
_COMPLETED_EVENTS: frozenset[str] = frozenset(
    {"TaskCompleted", "TaskCompletedEvent", "task.completed", "task_completed"},
)
_REOPENED_EVENTS: frozenset[str] = frozenset(
    {"TaskReopened", "TaskReopenedEvent", "task.reopened", "task_reopened"},
)
_DELETED_EVENTS: frozenset[str] = frozenset(
    {
        "TaskDeleted",
        "TaskSoftDeleted",
        "TaskDeletedEvent",
        "TaskSoftDeletedEvent",
        "task.deleted",
        "task_deleted",
        "task_soft_deleted",
    },
)
_RESTORED_EVENTS: frozenset[str] = frozenset(
    {"TaskRestored", "TaskRestoredEvent", "task.restored", "task_restored"},
)
_REBUILD_EVENTS: frozenset[str] = frozenset(
    {"rebuild_requested", "analytics.rebuild_requested"},
)

_ACTION_PREFIX = "actions."
_METRIC_LIFETIME_SUM = "task_lifetime_seconds_sum"
_METRIC_LIFETIME_COUNT = "task_lifetime_tasks_count"
_SIGNED_TASK_COUNTER_KEYS: frozenset[str] = frozenset(
    {
        "total_tasks",
        "active_tasks",
        "completed_tasks",
        "deleted_tasks",
        _METRIC_LIFETIME_SUM,
        _METRIC_LIFETIME_COUNT,
    },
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
        "deleted_tasks",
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

_STATE_IS_COMPLETED = "task_state.is_completed"
_STATE_IS_DELETED = "task_state.is_deleted"
_STATE_ASSIGNEE_ID = "task_state.assignee_id"
_STATE_CREATED_TS = "task_state.created_ts"
_STATE_COMPLETED_TS = "task_state.completed_ts"
_STATE_LIFETIME_COUNTED = "task_state.lifetime_counted"
_STATE_LIFETIME_SECONDS = "task_state.lifetime_seconds"

_MYSQL_RETRYABLE_ERRNOS: frozenset[int] = frozenset({1205, 1213})


class _DuplicateSummaryEventError(Exception):
    pass


def _is_retryable_mysql_error(exc: BaseException) -> bool:
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        orig = getattr(current, "orig", None)
        for obj in (orig, current):
            if obj is None:
                continue
            args = getattr(obj, "args", ())
            if args and isinstance(args[0], int) and args[0] in _MYSQL_RETRYABLE_ERRNOS:
                return True
        if current.__cause__ is not None:
            stack.append(current.__cause__)
        if current.__context__ is not None:
            stack.append(current.__context__)
    return False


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


def _dt_to_unix_ts(value: dt.datetime) -> int:
    return int(value.replace(tzinfo=dt.UTC).timestamp())


def _extract_metadata_dict(payload: Mapping[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for key in ("payload", "metadata"):
        raw = payload.get(key)
        if isinstance(raw, Mapping):
            merged.update(raw)
        elif isinstance(raw, str) and raw.strip():
            try:
                decoded = json.loads(raw)
            except json.JSONDecodeError:
                decoded = None
            if isinstance(decoded, Mapping):
                merged.update(decoded)
    return merged


_EXPLICIT_ASSIGNEE_KEYS: tuple[str, ...] = (
    "assignee_id",
    "assigneeId",
    "executor_id",
    "executorId",
    "assigned_to",
    "assignedTo",
)


def _has_explicit_assignee_key(
    payload: Mapping[str, Any],
    metadata: Mapping[str, Any] | None = None,
) -> bool:
    for key in _EXPLICIT_ASSIGNEE_KEYS:
        if key in payload:
            return True
        if metadata is not None and key in metadata:
            return True
    return False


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


def _coerce_bool(value: Any) -> bool | None:
    if value is None:
        return None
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
            coerced = _coerce_bool(source.get(key))
            if coerced is not None:
                return coerced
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


def _weighted_lifetime_from_metrics(metrics: Mapping[str, float]) -> float | None:
    count = metrics.get(_METRIC_LIFETIME_COUNT, 0.0)
    if count > 0.0:
        total_seconds = max(metrics.get(_METRIC_LIFETIME_SUM, 0.0), 0.0)
        return round(total_seconds / count, 2)
    return None


@dataclass
class _TaskState:
    exists: bool = False
    is_completed: bool = False
    is_deleted: bool = False
    assignee_id: int | None = None
    created_ts: int | None = None
    completed_ts: int | None = None
    lifetime_counted: bool = False
    lifetime_seconds: int = 0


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
    deleted_tasks: int = 0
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
            "deleted_tasks": self.deleted_tasks,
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
            deleted_tasks=int(data.get("deleted_tasks", 0)),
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
    deleted_tasks: int = 0
    period_start: dt.date | None = None
    period_end: dt.date | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "total_tasks": self.total_tasks,
            "active_tasks": self.active_tasks,
            "completed_tasks": self.completed_tasks,
            "deleted_tasks": self.deleted_tasks,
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
            deleted_tasks=int(data.get("deleted_tasks", 0)),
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
    deleted_tasks: int = 0
    period_start: dt.date | None = None
    period_end: dt.date | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "board_id": self.board_id,
            "total_tasks": self.total_tasks,
            "active_tasks": self.active_tasks,
            "completed_tasks": self.completed_tasks,
            "deleted_tasks": self.deleted_tasks,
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
            deleted_tasks=int(data.get("deleted_tasks", 0)),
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
    deleted_tasks: int = 0
    period_start: dt.date | None = None
    period_end: dt.date | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "company_id": self.company_id,
            "total_tasks": self.total_tasks,
            "active_tasks": self.active_tasks,
            "completed_tasks": self.completed_tasks,
            "deleted_tasks": self.deleted_tasks,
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
            deleted_tasks=int(data.get("deleted_tasks", 0)),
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
    deleted_tasks: int = 0
    period_start: dt.date | None = None
    period_end: dt.date | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_actions": self.total_actions,
            "actions_by_type": dict(self.actions_by_type),
            "total_tasks": self.total_tasks,
            "active_tasks": self.active_tasks,
            "completed_tasks": self.completed_tasks,
            "deleted_tasks": self.deleted_tasks,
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
            deleted_tasks=int(data.get("deleted_tasks", 0)),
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
        php_client: PHPClient | None = None,
        redis_client: RedisClient | None = None,
        cache_ttl: int | None = None,
        final_column_ids: Collection[int] | None = None,
    ) -> None:
        self._summary_repository = summary_repository
        self._action_log_repository = action_log_repository
        self._dwell_time_repository = dwell_time_repository
        self._task_load_repository = task_load_repository
        self._ktu_repository = ktu_repository
        self._php_client = php_client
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
        session = self._get_async_session()
        if session is not None:
            stmt = (
                select(AnalyticsSummaryModel.id)
                .where(
                    AnalyticsSummaryModel.scope_type == "system",
                    AnalyticsSummaryModel.scope_id == bucket_id,
                    AnalyticsSummaryModel.metric_key == metric_key,
                    AnalyticsSummaryModel.period_start == _SUMMARY_DEDUP_MARKER_DATE,
                    AnalyticsSummaryModel.period_end == _SUMMARY_DEDUP_MARKER_DATE,
                )
                .limit(1)
            )
            return (await session.scalar(stmt)) is not None

        rows = await self._summary_repository.get_summary(
            scope_type="system",
            scope_id=bucket_id,
            period_start=_SUMMARY_DEDUP_MARKER_DATE,
            period_end=_SUMMARY_DEDUP_MARKER_DATE,
        )
        return any(row.metric_key == metric_key for row in rows)

    async def _mark_event_processed(self, event_id: str, occurred_at: dt.datetime) -> None:
        metric_key, bucket_id = _summary_dedup_key_and_bucket(event_id)
        session = self._get_async_session()
        if session is not None:
            insert_stmt = (
                mysql_insert(AnalyticsSummaryModel)
                .prefix_with("IGNORE")
                .values(
                    scope_type="system",
                    scope_id=bucket_id,
                    metric_key=metric_key,
                    metric_value=Decimal("1"),
                    period_start=_SUMMARY_DEDUP_MARKER_DATE,
                    period_end=_SUMMARY_DEDUP_MARKER_DATE,
                    calculated_at=occurred_at.replace(microsecond=0),
                )
            )
            result = await session.execute(insert_stmt)
            if getattr(result, "rowcount", 1) == 0:
                raise _DuplicateSummaryEventError(event_id)
            return

        await self._upsert_summary(
            scope_type="system",
            scope_id=bucket_id,
            metric_key=metric_key,
            metric_value=Decimal("1"),
            period_start=_SUMMARY_DEDUP_MARKER_DATE,
            period_end=_SUMMARY_DEDUP_MARKER_DATE,
            calculated_at=occurred_at,
        )

    async def _load_task_state(self, task_id: int | None) -> _TaskState:
        if task_id is None:
            return _TaskState()
        session = self._get_async_session()
        if session is None:
            return _TaskState()

        stmt = select(AnalyticsSummaryModel).where(
            AnalyticsSummaryModel.scope_type == "system",
            AnalyticsSummaryModel.scope_id == task_id,
            AnalyticsSummaryModel.period_start == _TASK_STATE_MARKER_DATE,
            AnalyticsSummaryModel.period_end == _TASK_STATE_MARKER_DATE,
        )
        rows = list((await session.scalars(stmt)).all())
        if not rows:
            return _TaskState()

        by_key = {row.metric_key: int(round(float(row.metric_value))) for row in rows}
        raw_assignee_id = by_key.get(_STATE_ASSIGNEE_ID)
        resolved_assignee_id = (
            raw_assignee_id if (raw_assignee_id is not None and raw_assignee_id > 0) else None
        )
        return _TaskState(
            exists=True,
            is_completed=bool(by_key.get(_STATE_IS_COMPLETED, 0)),
            is_deleted=bool(by_key.get(_STATE_IS_DELETED, 0)),
            assignee_id=resolved_assignee_id,
            created_ts=by_key.get(_STATE_CREATED_TS),
            completed_ts=by_key.get(_STATE_COMPLETED_TS),
            lifetime_counted=bool(by_key.get(_STATE_LIFETIME_COUNTED, 0)),
            lifetime_seconds=max(by_key.get(_STATE_LIFETIME_SECONDS, 0), 0),
        )

    async def _save_task_state(
        self,
        task_id: int | None,
        state: _TaskState,
        event_dt: dt.datetime,
    ) -> None:
        if task_id is None or self._get_async_session() is None:
            return

        fields: dict[str, int] = {
            _STATE_IS_COMPLETED: 1 if state.is_completed else 0,
            _STATE_IS_DELETED: 1 if state.is_deleted else 0,
            _STATE_LIFETIME_COUNTED: 1 if state.lifetime_counted else 0,
            _STATE_LIFETIME_SECONDS: max(state.lifetime_seconds, 0),
            _STATE_ASSIGNEE_ID: (
                state.assignee_id if state.assignee_id is not None and state.assignee_id > 0 else 0
            ),
        }
        if state.created_ts is not None:
            fields[_STATE_CREATED_TS] = state.created_ts
        if state.completed_ts is not None:
            fields[_STATE_COMPLETED_TS] = state.completed_ts

        for metric_key, value in sorted(fields.items()):
            await self._upsert_summary(
                scope_type="system",
                scope_id=task_id,
                metric_key=metric_key,
                metric_value=Decimal(value),
                period_start=_TASK_STATE_MARKER_DATE,
                period_end=_TASK_STATE_MARKER_DATE,
                calculated_at=event_dt,
            )

    async def _open_initial_dwell_interval(
        self,
        *,
        task_id: int,
        column_id: int,
        project_id: int,
        board_id: int,
        entered_at: dt.datetime,
        user_id: int | None,
    ) -> None:
        normalized_entered = entered_at.replace(microsecond=0)
        session = self._get_async_session()
        if session is None:
            if self._dwell_time_repository is not None:
                await self._dwell_time_repository.open_interval(
                    task_id=task_id,
                    column_id=column_id,
                    project_id=project_id,
                    board_id=board_id,
                    entered_at=normalized_entered,
                    user_id=user_id,
                )
            return

        existing_stmt = (
            select(TaskDwellTimeModel.id)
            .where(
                TaskDwellTimeModel.task_id == task_id,
                TaskDwellTimeModel.column_id == column_id,
                (TaskDwellTimeModel.entered_at == normalized_entered)
                | TaskDwellTimeModel.left_at.is_(None),
            )
            .limit(1)
        )
        if (await session.scalar(existing_stmt)) is not None:
            return

        session.add(
            TaskDwellTimeModel(
                task_id=task_id,
                column_id=column_id,
                project_id=project_id,
                board_id=board_id,
                entered_at=normalized_entered,
                left_at=None,
                dwell_seconds=None,
                user_id=user_id,
            )
        )
        await session.flush()

    async def _resolve_task_created_ts(
        self,
        task_id: int | None,
        state: _TaskState,
    ) -> int | None:
        if state.created_ts is not None:
            return state.created_ts
        if task_id is None:
            return None
        session = self._get_async_session()
        if session is None:
            return None
        earliest_entered = await session.scalar(
            select(func.min(TaskDwellTimeModel.entered_at)).where(
                TaskDwellTimeModel.task_id == task_id
            )
        )
        if isinstance(earliest_entered, dt.datetime):
            return _dt_to_unix_ts(earliest_entered)
        return None

    async def _fetch_final_column_ids_from_php(
        self,
        *,
        board_id: int | None,
        project_id: int | None,
    ) -> frozenset[int] | None:
        if self._php_client is None:
            return None
        if board_id is not None:
            columns = await self._php_client.get_board_columns(board_id)
        elif project_id is not None:
            columns = await self._php_client.get_project_columns(project_id)
        else:
            return None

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
            if _coerce_bool(raw_final) is True:
                final_ids.add(col_id)
        return frozenset(final_ids)

    async def _resolve_move_final_flags(
        self,
        payload: Mapping[str, Any],
        metadata: Mapping[str, Any] | None,
        *,
        board_id: int | None,
        project_id: int | None,
        state: _TaskState,
    ) -> tuple[bool, bool]:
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

        effective_final_ids: frozenset[int] = self._final_column_ids
        needs_php_lookup = is_final is None or (
            was_final is None and old_col is not None and not state.exists
        )
        if needs_php_lookup and not effective_final_ids:
            fetched = await self._fetch_final_column_ids_from_php(
                board_id=board_id,
                project_id=project_id,
            )
            if fetched is not None:
                effective_final_ids = fetched

        if was_final is not None:
            resolved_was_final = was_final
        elif old_col is not None and effective_final_ids:
            resolved_was_final = old_col in effective_final_ids
        else:
            resolved_was_final = state.is_completed

        if is_final is not None:
            resolved_is_final = is_final
        elif new_col is not None and effective_final_ids:
            resolved_is_final = new_col in effective_final_ids
        else:
            resolved_is_final = False

        return resolved_was_final, resolved_is_final

    async def _load_aggregated_summary_metrics(
        self,
        *,
        scope_type: ScopeType,
        scope_id: int,
        period_start: dt.date | None,
        period_end: dt.date | None,
        for_update: bool = False,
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
            stmt = select(AnalyticsSummaryModel).where(
                AnalyticsSummaryModel.scope_type == scope_type,
                AnalyticsSummaryModel.scope_id == scope_id,
                AnalyticsSummaryModel.period_start == period_start,
                AnalyticsSummaryModel.period_end == period_end,
            )
            if for_update:
                stmt = stmt.with_for_update()
            rows = list((await session.scalars(stmt)).all())
            return {row.metric_key: float(row.metric_value) for row in rows}

        daily_filters: list[ColumnElement[bool]] = [
            AnalyticsSummaryModel.scope_type == scope_type,
            AnalyticsSummaryModel.scope_id == scope_id,
            AnalyticsSummaryModel.period_start.is_not(None),
            AnalyticsSummaryModel.period_end.is_not(None),
            AnalyticsSummaryModel.period_start == AnalyticsSummaryModel.period_end,
            AnalyticsSummaryModel.period_start.not_in(_MARKER_DATES),
        ]
        if period_start is not None:
            daily_filters.append(AnalyticsSummaryModel.period_start >= period_start)
        if period_end is not None:
            daily_filters.append(AnalyticsSummaryModel.period_end <= period_end)

        if for_update:
            lock_stmt = (
                select(
                    AnalyticsSummaryModel.metric_key,
                    AnalyticsSummaryModel.metric_value,
                )
                .where(*daily_filters)
                .with_for_update()
            )
            raw_rows: Sequence[Any] = (await session.execute(lock_stmt)).all()
            if raw_rows:
                sums: dict[str, float] = {}
                counts: dict[str, int] = {}
                for key, val in raw_rows:
                    metric_key = str(key)
                    sums[metric_key] = sums.get(metric_key, 0.0) + float(val)
                    counts[metric_key] = counts.get(metric_key, 0) + 1
                return {
                    k: (sums[k] / counts[k] if k in _AVG_SUMMARY_METRIC_KEYS else sums[k])
                    for k in sums
                }
        else:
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
        metrics: Mapping[str, float],
        completed_tasks: int,
        project_id: int | None = None,
        board_id: int | None = None,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
    ) -> float | None:
        weighted = _weighted_lifetime_from_metrics(metrics)
        if weighted is not None:
            return weighted
        if completed_tasks <= 0:
            return None
        if _METRIC_LIFETIME_COUNT in metrics:
            return None
        if "avg_task_lifetime_seconds" in metrics:
            return round(metrics["avg_task_lifetime_seconds"], 2)

        session = self._get_async_session()
        if session is None:
            return None

        open_tasks_subq = select(TaskDwellTimeModel.task_id).where(
            TaskDwellTimeModel.left_at.is_(None)
        )
        filters: list[ColumnElement[bool]] = [
            TaskDwellTimeModel.dwell_seconds.is_not(None),
            TaskDwellTimeModel.task_id.not_in(open_tasks_subq),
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

    async def _atomic_increment_daily_deltas(
        self,
        *,
        scope_type: ScopeType,
        scope_id: int,
        event_date: dt.date,
        event_dt: dt.datetime,
        deltas: Mapping[str, Decimal],
    ) -> dict[str, Decimal]:
        session = self._get_async_session()
        normalized_calc = event_dt.replace(microsecond=0)

        if session is None:
            existing_rows = await self._summary_repository.get_summary(
                scope_type=scope_type,
                scope_id=scope_id,
                period_start=event_date,
                period_end=event_date,
            )
            existing_by_key = {row.metric_key: Decimal(row.metric_value) for row in existing_rows}
            for metric_key, delta in sorted(deltas.items()):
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
                    calculated_at=normalized_calc,
                )
            return existing_by_key

        for metric_key, delta in sorted(deltas.items()):
            insert_stmt = mysql_insert(AnalyticsSummaryModel).values(
                scope_type=scope_type,
                scope_id=scope_id,
                metric_key=metric_key,
                metric_value=delta,
                period_start=event_date,
                period_end=event_date,
                calculated_at=normalized_calc,
            )
            upsert_stmt = insert_stmt.on_duplicate_key_update(
                metric_value=AnalyticsSummaryModel.metric_value + insert_stmt.inserted.metric_value,
                calculated_at=insert_stmt.inserted.calculated_at,
            )
            await session.execute(upsert_stmt)

        rows_stmt = (
            select(AnalyticsSummaryModel)
            .where(
                AnalyticsSummaryModel.scope_type == scope_type,
                AnalyticsSummaryModel.scope_id == scope_id,
                AnalyticsSummaryModel.period_start == event_date,
                AnalyticsSummaryModel.period_end == event_date,
            )
            .execution_options(populate_existing=True)
        )
        current_rows = list((await session.scalars(rows_stmt)).all())
        return {row.metric_key: Decimal(row.metric_value) for row in current_rows}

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
            for_update=True,
        )
        total_tasks = max(int(round(daily_metrics.get("total_tasks", 0.0))), 0)
        completed_tasks = max(int(round(daily_metrics.get("completed_tasks", 0.0))), 0)
        deleted_tasks = max(int(round(daily_metrics.get("deleted_tasks", 0.0))), 0)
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
            "deleted_tasks": Decimal(deleted_tasks),
        }
        for key in deltas:
            if key.startswith(_ACTION_PREFIX):
                updates[key] = Decimal(max(int(round(daily_metrics.get(key, 0.0))), 0))

        if scope_type in ("project", "board", "system"):
            conversion = _compute_conversion_rate(total_tasks, completed_tasks)
            updates["conversion_rate"] = Decimal(f"{conversion:.2f}")
            lifetime_count = max(int(round(daily_metrics.get(_METRIC_LIFETIME_COUNT, 0.0))), 0)
            lifetime_sum = max(int(round(daily_metrics.get(_METRIC_LIFETIME_SUM, 0.0))), 0)
            if lifetime_count > 0:
                updates[_METRIC_LIFETIME_SUM] = Decimal(lifetime_sum)
                updates[_METRIC_LIFETIME_COUNT] = Decimal(lifetime_count)
                updates["avg_task_lifetime_seconds"] = Decimal(
                    f"{round(lifetime_sum / lifetime_count, 2):.2f}"
                )
            elif _METRIC_LIFETIME_COUNT in existing_keys:
                updates[_METRIC_LIFETIME_SUM] = Decimal("0")
                updates[_METRIC_LIFETIME_COUNT] = Decimal("0")

        for metric_key, metric_value in sorted(updates.items()):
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
        if not deltas:
            return

        current_by_key = await self._atomic_increment_daily_deltas(
            scope_type=scope_type,
            scope_id=scope_id,
            event_date=event_date,
            event_dt=event_dt,
            deltas=deltas,
        )

        if scope_type in ("project", "board", "system"):
            total_tasks = max(int(current_by_key.get("total_tasks", Decimal("0"))), 0)
            completed_tasks = max(int(current_by_key.get("completed_tasks", Decimal("0"))), 0)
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

            lifetime_count = current_by_key.get(_METRIC_LIFETIME_COUNT, Decimal("0"))
            if lifetime_count > 0:
                lifetime_sum = max(
                    current_by_key.get(_METRIC_LIFETIME_SUM, Decimal("0")),
                    Decimal("0"),
                )
                avg_val = round(float(lifetime_sum) / float(lifetime_count), 2)
                await self._upsert_summary(
                    scope_type=scope_type,
                    scope_id=scope_id,
                    metric_key="avg_task_lifetime_seconds",
                    metric_value=Decimal(f"{avg_val:.2f}"),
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

        entity_type = payload.get("entity_type") or payload.get("entityType")
        is_task_entity = isinstance(entity_type, str) and entity_type.strip().lower() == "task"
        task_keys = (
            ("task_id", "taskId", "entity_id", "entityId")
            if is_task_entity
            else ("task_id", "taskId")
        )
        task_id = _extract_int(payload, *task_keys, metadata=metadata)
        company_id = _extract_int(payload, "company_id", "companyId", metadata=metadata)
        project_id = _extract_int(payload, "project_id", "projectId", metadata=metadata)
        board_id = _extract_int(payload, "board_id", "boardId", metadata=metadata)
        actor_user_id = _extract_int(
            payload,
            "user_id",
            "userId",
            "created_by",
            "createdBy",
            "moved_by",
            "movedBy",
            "author_id",
            "authorId",
            metadata=metadata,
        )
        explicit_assignee_id = _extract_int(
            payload,
            "assignee_id",
            "assigneeId",
            "executor_id",
            "executorId",
            "assigned_to",
            "assignedTo",
            metadata=metadata,
        )

        state = await self._load_task_state(task_id)
        state_dirty = False

        action_deltas: dict[str, Decimal] = {
            "total_actions": Decimal("1"),
            f"{_ACTION_PREFIX}{raw_event}": Decimal("1"),
        }
        task_deltas: dict[str, Decimal] = {}
        lifetime_deltas: dict[str, Decimal] = {}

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

        async def _mark_completed() -> None:
            nonlocal state_dirty
            task_deltas["completed_tasks"] = Decimal("1")
            task_deltas["active_tasks"] = Decimal("-1")
            created_ts = await self._resolve_task_created_ts(task_id, state)
            completed_ts = _dt_to_unix_ts(event_dt)
            state.is_completed = True
            state.completed_ts = completed_ts
            if created_ts is not None:
                lifetime = max(completed_ts - created_ts, 0)
                lifetime_deltas[_METRIC_LIFETIME_SUM] = Decimal(lifetime)
                lifetime_deltas[_METRIC_LIFETIME_COUNT] = Decimal("1")
                state.created_ts = created_ts
                state.lifetime_counted = True
                state.lifetime_seconds = lifetime
            state_dirty = True

        def _mark_reopened() -> None:
            nonlocal state_dirty
            task_deltas["active_tasks"] = Decimal("1")
            task_deltas["completed_tasks"] = Decimal("-1")
            if state.lifetime_counted:
                lifetime_deltas[_METRIC_LIFETIME_SUM] = Decimal(-state.lifetime_seconds)
                lifetime_deltas[_METRIC_LIFETIME_COUNT] = Decimal("-1")
                state.lifetime_counted = False
                state.lifetime_seconds = 0
            state.is_completed = False
            state_dirty = True

        if raw_event in _CREATED_EVENTS:
            is_comp = bool(explicit_completed)
            task_deltas["total_tasks"] = Decimal("1")
            if is_comp:
                task_deltas["completed_tasks"] = Decimal("1")
            else:
                task_deltas["active_tasks"] = Decimal("1")
            created_ts = _dt_to_unix_ts(event_dt)
            state.exists = True
            state.is_completed = is_comp
            state.is_deleted = False
            state.created_ts = created_ts
            if raw_event == "TaskCreated" or _has_explicit_assignee_key(payload, metadata):
                state.assignee_id = (
                    explicit_assignee_id
                    if (explicit_assignee_id is not None and explicit_assignee_id > 0)
                    else None
                )
            elif actor_user_id is not None and actor_user_id > 0:
                state.assignee_id = actor_user_id
            if is_comp:
                state.completed_ts = created_ts
                state.lifetime_counted = True
                state.lifetime_seconds = 0
                lifetime_deltas[_METRIC_LIFETIME_SUM] = Decimal("0")
                lifetime_deltas[_METRIC_LIFETIME_COUNT] = Decimal("1")
            state_dirty = True

            column_id = _extract_int(
                payload,
                "column_id",
                "columnId",
                "new_column_id",
                "newColumnId",
                metadata=metadata,
            )
            if (
                task_id is not None
                and column_id is not None
                and project_id is not None
                and board_id is not None
            ):
                await self._open_initial_dwell_interval(
                    task_id=task_id,
                    column_id=column_id,
                    project_id=project_id,
                    board_id=board_id,
                    entered_at=event_dt,
                    user_id=state.assignee_id or actor_user_id,
                )
        elif raw_event in _COMPLETED_EVENTS:
            if not (state.exists and state.is_completed):
                await _mark_completed()
        elif raw_event in _REOPENED_EVENTS:
            if not state.exists or state.is_completed:
                _mark_reopened()
        elif raw_event in _DELETED_EVENTS:
            if not (state.exists and state.is_deleted):
                was_comp = (
                    explicit_completed if explicit_completed is not None else state.is_completed
                )
                task_deltas["total_tasks"] = Decimal("-1")
                task_deltas["deleted_tasks"] = Decimal("1")
                if was_comp:
                    task_deltas["completed_tasks"] = Decimal("-1")
                    if state.lifetime_counted:
                        lifetime_deltas[_METRIC_LIFETIME_SUM] = Decimal(-state.lifetime_seconds)
                        lifetime_deltas[_METRIC_LIFETIME_COUNT] = Decimal("-1")
                        state.lifetime_counted = False
                else:
                    task_deltas["active_tasks"] = Decimal("-1")
                state.exists = True
                state.is_completed = was_comp
                state.is_deleted = True
                state_dirty = True
        elif raw_event in _RESTORED_EVENTS:
            was_comp = explicit_completed if explicit_completed is not None else state.is_completed
            task_deltas["total_tasks"] = Decimal("1")
            task_deltas["deleted_tasks"] = Decimal("-1")
            if was_comp:
                task_deltas["completed_tasks"] = Decimal("1")
                if (
                    state.created_ts is not None
                    and state.completed_ts is not None
                    and not state.lifetime_counted
                ):
                    lifetime = max(state.completed_ts - state.created_ts, 0)
                    lifetime_deltas[_METRIC_LIFETIME_SUM] = Decimal(lifetime)
                    lifetime_deltas[_METRIC_LIFETIME_COUNT] = Decimal("1")
                    state.lifetime_counted = True
                    state.lifetime_seconds = lifetime
            else:
                task_deltas["active_tasks"] = Decimal("1")
            state.exists = True
            state.is_completed = was_comp
            state.is_deleted = False
            state_dirty = True
        elif raw_event in _MOVED_EVENTS:
            resolved_was_final, resolved_is_final = await self._resolve_move_final_flags(
                payload,
                metadata,
                board_id=board_id,
                project_id=project_id,
                state=state,
            )
            if resolved_was_final != resolved_is_final:
                if resolved_is_final:
                    await _mark_completed()
                else:
                    _mark_reopened()

        scope_deltas_map: dict[tuple[ScopeType, int], dict[str, Decimal]] = {}

        def _add_deltas(
            scope_type: ScopeType,
            scope_id: int,
            extra: Mapping[str, Decimal],
        ) -> None:
            if not extra:
                return
            target = scope_deltas_map.setdefault((scope_type, scope_id), {})
            for key, delta in extra.items():
                target[key] = target.get(key, Decimal("0")) + delta

        non_user_deltas: dict[str, Decimal] = {**action_deltas, **task_deltas}
        non_user_with_lifetime: dict[str, Decimal] = {**non_user_deltas, **lifetime_deltas}

        _add_deltas("system", 0, non_user_with_lifetime)
        if company_id is not None:
            _add_deltas("company", company_id, non_user_deltas)
        if project_id is not None:
            _add_deltas("project", project_id, non_user_with_lifetime)
        if board_id is not None:
            _add_deltas("board", board_id, non_user_with_lifetime)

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
            if old_uid is None and state.exists:
                old_uid = state.assignee_id
            new_uid = _extract_int(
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
            is_comp = explicit_completed if explicit_completed is not None else state.is_completed
            if actor_user_id is not None:
                _add_deltas("user", actor_user_id, action_deltas)
            elif new_uid is not None:
                _add_deltas("user", new_uid, action_deltas)
            elif old_uid is not None:
                _add_deltas("user", old_uid, action_deltas)

            if old_uid is not None and old_uid != new_uid:
                old_task_deltas: dict[str, Decimal] = {
                    "total_tasks": Decimal("-1"),
                    "completed_tasks" if is_comp else "active_tasks": Decimal("-1"),
                }
                _add_deltas("user", old_uid, old_task_deltas)
            if new_uid is not None and new_uid != old_uid:
                new_task_deltas: dict[str, Decimal] = {
                    "total_tasks": Decimal("1"),
                    "completed_tasks" if is_comp else "active_tasks": Decimal("1"),
                }
                _add_deltas("user", new_uid, new_task_deltas)

            if new_uid is not None or old_uid is not None:
                state.exists = True
                state.assignee_id = new_uid if (new_uid is not None and new_uid > 0) else None
                state_dirty = True
        else:
            has_explicit_assignee = _has_explicit_assignee_key(payload, metadata)
            if raw_event == "TaskCreated" or has_explicit_assignee:
                task_owner_id = (
                    explicit_assignee_id
                    if (explicit_assignee_id is not None and explicit_assignee_id > 0)
                    else None
                )
            elif state.exists:
                task_owner_id = state.assignee_id
            else:
                task_owner_id = actor_user_id
            action_user_id = actor_user_id if actor_user_id is not None else task_owner_id

            if action_user_id is not None and action_user_id > 0:
                _add_deltas("user", action_user_id, action_deltas)
            if task_owner_id is not None and task_owner_id > 0 and task_deltas:
                _add_deltas("user", task_owner_id, task_deltas)

        affected: list[tuple[ScopeType, int, dt.date]] = []
        for scope_type, scope_id in sorted(scope_deltas_map.keys()):
            await self._apply_scope_deltas(
                scope_type=scope_type,
                scope_id=scope_id,
                event_date=event_date,
                event_dt=event_dt,
                deltas=scope_deltas_map[(scope_type, scope_id)],
            )
            affected.append((scope_type, scope_id, event_date))

        if state_dirty:
            await self._save_task_state(task_id, state, event_dt)

        if event_id is not None:
            await self._mark_event_processed(event_id, event_dt)

        return affected

    async def handle_event(
        self,
        payload: Mapping[str, Any],
        *,
        refresh_cache: bool = True,
    ) -> list[tuple[ScopeType, int, dt.date]]:
        metadata: dict[str, Any] = _extract_metadata_dict(payload)
        event_id = _extract_event_id(payload, metadata=metadata)

        session = self._get_async_session()
        if session is not None:
            if not session.in_transaction():
                for attempt in range(15):
                    try:
                        async with session.begin():
                            affected = await self._handle_event_in_transaction(
                                payload,
                                event_id=event_id,
                                metadata=metadata,
                            )
                        break
                    except _DuplicateSummaryEventError:
                        return []
                    except OperationalError as exc:
                        if _is_retryable_mysql_error(exc) and attempt < 14:
                            await asyncio.sleep(0.015 * (attempt + 1) + random.uniform(0.0, 0.02))
                            continue
                        raise
            else:
                try:
                    async with session.begin_nested():
                        affected = await self._handle_event_in_transaction(
                            payload,
                            event_id=event_id,
                            metadata=metadata,
                        )
                except _DuplicateSummaryEventError:
                    return []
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

        for (scope_type, scope_id), dates in sorted(unique_scopes.items()):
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
        deleted_tasks = max(int(round(metrics.get("deleted_tasks", 0.0))), 0)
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
            if dynamics and not any(
                k in metrics for k in ("total_tasks", "active_tasks", "completed_tasks")
            ):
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
            deleted_tasks=deleted_tasks,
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
                "deleted_tasks": _persist_counter_value(
                    metrics, "deleted_tasks", dto.deleted_tasks, period_start, period_end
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
        deleted_tasks = max(int(round(metrics.get("deleted_tasks", 0.0))), 0)
        active_tasks = _resolve_active_tasks(
            total_tasks,
            max(int(round(metrics.get("active_tasks", 0.0))), 0),
            completed_tasks,
        )
        conversion_rate = _compute_conversion_rate(total_tasks, completed_tasks)

        avg_lifetime = await self._compute_avg_task_lifetime_seconds(
            metrics=metrics,
            completed_tasks=completed_tasks,
            project_id=project_id,
            period_start=period_start,
            period_end=period_end,
        )

        dto = ProjectSummaryDto(
            project_id=project_id,
            total_tasks=total_tasks,
            active_tasks=active_tasks,
            completed_tasks=completed_tasks,
            deleted_tasks=deleted_tasks,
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
                "deleted_tasks": _persist_counter_value(
                    metrics, "deleted_tasks", dto.deleted_tasks, period_start, period_end
                ),
                "conversion_rate": Decimal(f"{dto.conversion_rate:.2f}"),
            }
            if dto.avg_task_lifetime_seconds is not None:
                persist_metrics["avg_task_lifetime_seconds"] = Decimal(
                    f"{dto.avg_task_lifetime_seconds:.2f}"
                )
            if metrics.get(_METRIC_LIFETIME_COUNT, 0.0) > 0:
                persist_metrics[_METRIC_LIFETIME_SUM] = Decimal(
                    int(round(max(metrics.get(_METRIC_LIFETIME_SUM, 0.0), 0.0)))
                )
                persist_metrics[_METRIC_LIFETIME_COUNT] = Decimal(
                    int(round(metrics[_METRIC_LIFETIME_COUNT]))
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
        deleted_tasks = max(int(round(metrics.get("deleted_tasks", 0.0))), 0)
        active_tasks = _resolve_active_tasks(
            total_tasks,
            max(int(round(metrics.get("active_tasks", 0.0))), 0),
            completed_tasks,
        )
        conversion_rate = _compute_conversion_rate(total_tasks, completed_tasks)

        avg_lifetime = await self._compute_avg_task_lifetime_seconds(
            metrics=metrics,
            completed_tasks=completed_tasks,
            board_id=board_id,
            period_start=period_start,
            period_end=period_end,
        )

        dto = BoardSummaryDto(
            board_id=board_id,
            total_tasks=total_tasks,
            active_tasks=active_tasks,
            completed_tasks=completed_tasks,
            deleted_tasks=deleted_tasks,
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
                "deleted_tasks": _persist_counter_value(
                    metrics, "deleted_tasks", dto.deleted_tasks, period_start, period_end
                ),
                "conversion_rate": Decimal(f"{dto.conversion_rate:.2f}"),
            }
            if dto.avg_task_lifetime_seconds is not None:
                persist_metrics["avg_task_lifetime_seconds"] = Decimal(
                    f"{dto.avg_task_lifetime_seconds:.2f}"
                )
            if metrics.get(_METRIC_LIFETIME_COUNT, 0.0) > 0:
                persist_metrics[_METRIC_LIFETIME_SUM] = Decimal(
                    int(round(max(metrics.get(_METRIC_LIFETIME_SUM, 0.0), 0.0)))
                )
                persist_metrics[_METRIC_LIFETIME_COUNT] = Decimal(
                    int(round(metrics[_METRIC_LIFETIME_COUNT]))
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
        deleted_tasks = max(int(round(metrics.get("deleted_tasks", 0.0))), 0)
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
            deleted_tasks=deleted_tasks,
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
                "deleted_tasks": _persist_counter_value(
                    metrics, "deleted_tasks", dto.deleted_tasks, period_start, period_end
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
        deleted_tasks = max(int(round(metrics.get("deleted_tasks", 0.0))), 0)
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
                AnalyticsSummaryModel.period_start.not_in(_MARKER_DATES),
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
            metrics=metrics,
            completed_tasks=completed_tasks,
            period_start=period_start,
            period_end=period_end,
        )

        dto = SystemSummaryDto(
            total_actions=total_actions,
            actions_by_type=actions_by_type,
            total_tasks=total_tasks,
            active_tasks=active_tasks,
            completed_tasks=completed_tasks,
            deleted_tasks=deleted_tasks,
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
                "deleted_tasks": _persist_counter_value(
                    metrics, "deleted_tasks", dto.deleted_tasks, period_start, period_end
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
            if metrics.get(_METRIC_LIFETIME_COUNT, 0.0) > 0:
                persist_metrics[_METRIC_LIFETIME_SUM] = Decimal(
                    int(round(max(metrics.get(_METRIC_LIFETIME_SUM, 0.0), 0.0)))
                )
                persist_metrics[_METRIC_LIFETIME_COUNT] = Decimal(
                    int(round(metrics[_METRIC_LIFETIME_COUNT]))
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
