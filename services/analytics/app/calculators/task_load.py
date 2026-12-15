from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.db import AnalyticsSummaryModel, UserTaskLoadModel
from app.infrastructure.php_client import PHPClient, PHPNotFoundError
from app.infrastructure.repositories import (
    AnalyticsSummaryRepository,
    ScopeType,
    UserTaskLoadRepository,
)

__all__ = [
    "AverageLoadDto",
    "DailyLoadPointDto",
    "TaskLoadCalculator",
    "TaskLoadDynamicsDto",
    "UserCompanyMembershipDto",
    "UserProjectLoadDto",
    "WeeklyLoadPointDto",
]

Granularity = Literal["day", "week"]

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
_UPDATED_EVENTS: frozenset[str] = frozenset(
    {"TaskUpdated", "TaskUpdatedEvent", "task.updated", "task_updated"},
)
_PROJECT_MEMBER_ADDED_EVENTS: frozenset[str] = frozenset(
    {
        "ProjectCreated",
        "ProjectCreatedEvent",
        "project.created",
        "project_created",
        "InvitationAccepted",
        "InvitationAcceptedEvent",
        "invitation.accepted",
        "invitation_accepted",
        "ProjectMemberAdded",
        "ProjectMemberAddedEvent",
        "project.member_added",
        "project.member.added",
        "project_member_added",
    },
)
_BOARD_CREATED_EVENTS: frozenset[str] = frozenset(
    {
        "BoardCreated",
        "BoardCreatedEvent",
        "board.created",
        "board_created",
    },
)
_COMPANY_CREATED_EVENTS: frozenset[str] = frozenset(
    {
        "CompanyCreated",
        "CompanyCreatedEvent",
        "company.created",
        "company_created",
    },
)
_EXPLICIT_ASSIGNEE_KEYS: tuple[str, ...] = (
    "assignee_id",
    "assigneeId",
    "assigned_to",
    "assignedTo",
    "executor_id",
    "executorId",
)
_PROJECT_MEMBER_REMOVED_EVENTS: frozenset[str] = frozenset(
    {
        "ProjectMemberRemoved",
        "ProjectMemberRemovedEvent",
        "project.member_removed",
        "project.member.removed",
        "project_member_removed",
    },
)
_COMPANY_MEMBER_ADDED_EVENTS: frozenset[str] = frozenset(
    {
        "CompanyMemberAdded",
        "CompanyMemberRoleUpdated",
        "CompanyMemberAddedEvent",
        "CompanyMemberRoleUpdatedEvent",
        "company.member_added",
        "company.member.added",
        "company_member_added",
        "company.member_role_updated",
        "company.member.role_updated",
        "company_member_role_updated",
    },
)
_COMPANY_MEMBER_REMOVED_EVENTS: frozenset[str] = frozenset(
    {
        "CompanyMemberRemoved",
        "CompanyMemberRemovedEvent",
        "company.member_removed",
        "company.member.removed",
        "company_member_removed",
    },
)
_REBUILD_EVENTS: frozenset[str] = frozenset(
    {"rebuild_requested", "analytics.rebuild_requested"},
)

_METRIC_ACTIVE_PROJECTS = "active_projects_count"
_METRIC_ACCESSIBLE_BOARDS = "accessible_boards_count"
_METRIC_COMPANIES_COUNT = "companies_count"
_PREFIX_PROJECT_MEMBER = "project_membership."
_PREFIX_PROJECT_BOARDS = "project_boards."
_PREFIX_COMPANY_MEMBER = "company_membership."
_PREFIX_COMPANY_ROLE = "company_role."

_ROLE_SLUG_RE = re.compile(r"[^a-z0-9_-]+")


@dataclass(frozen=True)
class DailyLoadPointDto:
    date: dt.date
    total_tasks: int
    active_tasks: int
    completed_tasks: int


@dataclass(frozen=True)
class WeeklyLoadPointDto:
    week_start: dt.date
    week_end: dt.date
    iso_year: int
    iso_week: int
    avg_total_tasks: float
    avg_active_tasks: float
    avg_completed_tasks: float
    max_active_tasks: int
    last_total_tasks: int
    last_active_tasks: int
    last_completed_tasks: int
    days_count: int


@dataclass(frozen=True)
class AverageLoadDto:
    user_id: int
    project_id: int | None
    period_start: dt.date | None
    period_end: dt.date | None
    avg_total_tasks: float
    avg_active_tasks: float
    avg_completed_tasks: float
    days_count: int


@dataclass(frozen=True)
class TaskLoadDynamicsDto:
    user_id: int
    project_id: int | None
    granularity: Granularity
    period_start: dt.date | None
    period_end: dt.date | None
    daily: list[DailyLoadPointDto]
    weekly: list[WeeklyLoadPointDto]
    average: AverageLoadDto


@dataclass(frozen=True)
class UserProjectLoadDto:
    user_id: int
    active_projects_count: int
    accessible_boards_count: int
    project_ids: tuple[int, ...] = ()
    boards_by_project: dict[int, int] = field(default_factory=dict)


@dataclass(frozen=True)
class UserCompanyMembershipDto:
    user_id: int
    companies_count: int
    role_distribution: dict[str, int]
    company_roles: dict[int, str] = field(default_factory=dict)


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


def _normalize_date(value: dt.datetime | dt.date | str | int | float | None) -> dt.date:
    if isinstance(value, dt.date) and not isinstance(value, dt.datetime):
        return value
    return _normalize_datetime(value).date()


def _validate_date_period(period_start: dt.date | None, period_end: dt.date | None) -> None:
    if period_start is not None and period_end is not None and period_start > period_end:
        raise ValueError("period_start cannot be greater than period_end")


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


def _require_int(
    payload: Mapping[str, Any],
    field_label: str,
    *keys: str,
    metadata: Mapping[str, Any] | None = None,
) -> int:
    value = _extract_int(payload, *keys, metadata=metadata)
    if value is None:
        raise ValueError(f"Missing required field: {field_label}")
    return value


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


def _extract_int_list(
    payload: Mapping[str, Any],
    *keys: str,
    metadata: Mapping[str, Any] | None = None,
) -> list[int] | None:
    sources: tuple[Mapping[str, Any], ...] = (
        (payload, metadata) if metadata is not None else (payload,)
    )
    for key in keys:
        for source in sources:
            value = source.get(key)
            if isinstance(value, (list, tuple, set)):
                result: list[int] = []
                for item in value:
                    if isinstance(item, bool) or item is None:
                        continue
                    if isinstance(item, int):
                        result.append(item)
                    elif isinstance(item, str) and item.strip():
                        result.append(int(item.strip()))
                    elif isinstance(item, Mapping):
                        item_id = _extract_int_from_mapping(item, "id", "board_id", "boardId")
                        if item_id is not None:
                            result.append(item_id)
                return result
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


def _normalize_role(role: str | None, *, fallback: str = "member") -> str:
    if not role or not role.strip():
        return fallback
    slug = _ROLE_SLUG_RE.sub("_", role.strip().lower()).strip("_")
    if not slug:
        return fallback
    return slug[:32]


def _is_active_entity(entity: Mapping[str, Any]) -> bool:
    if entity.get("deleted_at") is not None or entity.get("deletedAt") is not None:
        return False
    is_deleted = _extract_bool(entity, "is_deleted", "isDeleted", "deleted")
    if is_deleted is True:
        return False
    is_archived = _extract_bool(entity, "is_archived", "isArchived", "archived")
    if is_archived is True:
        return False
    is_active = _extract_bool(entity, "is_active", "isActive", "active")
    if is_active is False:
        return False
    status = entity.get("status")
    if isinstance(status, str) and status.strip().lower() in {"deleted", "archived", "inactive"}:
        return False
    return True


def _extract_member_user_id(member: Mapping[str, Any]) -> int | None:
    direct = _extract_int_from_mapping(member, "user_id", "userId", "id")
    if direct is not None:
        return direct
    nested_user = member.get("user")
    if isinstance(nested_user, Mapping):
        return _extract_int_from_mapping(nested_user, "id", "user_id", "userId")
    return None


def _extract_member_role(member: Mapping[str, Any]) -> tuple[str | None, int | None]:
    role_obj = member.get("role")
    if isinstance(role_obj, Mapping):
        role_name = _extract_str(role_obj, "name", "code", "slug", "title")
        role_id = _extract_int_from_mapping(role_obj, "id", "role_id", "roleId")
        return role_name, role_id
    role_name = _extract_str(member, "role_name", "roleName", "role")
    role_id = _extract_int_from_mapping(member, "role_id", "roleId")
    return role_name, role_id


_DEDUP_MARKER_DATE = dt.date(1970, 1, 1)


def _extract_event_id(
    payload: Mapping[str, Any],
    metadata: Mapping[str, Any] | None = None,
) -> str | None:
    payload_dict: dict[str, Any] = dict(payload)
    meta_dict: dict[str, Any] | None = dict(metadata) if metadata is not None else None
    return _extract_str(
        payload_dict,
        "event_id",
        "eventId",
        "message_id",
        "messageId",
        "dedup_key",
        "dedupKey",
        metadata=meta_dict,
    )


def _dedup_key_and_bucket(event_id: str) -> tuple[str, int]:
    digest = hashlib.sha256(event_id.encode("utf-8")).hexdigest()
    bucket_id = int(digest[:8], 16) & 0x7FFFFFFF
    return f"task_load.event.{digest[:32]}", bucket_id


class TaskLoadCalculator:
    def __init__(
        self,
        repository: UserTaskLoadRepository,
        *,
        summary_repository: AnalyticsSummaryRepository | None = None,
        php_client: PHPClient | None = None,
        final_column_ids: Collection[int] | None = None,
    ) -> None:
        self._repository = repository
        self._summary_repository = summary_repository
        self._php_client = php_client
        self._final_column_ids: frozenset[int] = (
            frozenset(final_column_ids) if final_column_ids is not None else frozenset()
        )

    def _require_summary_repository(self) -> AnalyticsSummaryRepository:
        if self._summary_repository is None:
            raise RuntimeError("summary_repository is required for membership metrics")
        return self._summary_repository

    def _get_async_session(self) -> AsyncSession | None:
        repo_session = getattr(self._repository, "_session", None)
        if isinstance(repo_session, AsyncSession):
            return repo_session
        summary_session = getattr(self._summary_repository, "_session", None)
        if isinstance(summary_session, AsyncSession):
            return summary_session
        return None

    async def _upsert_daily_load(
        self,
        *,
        user_id: int,
        project_id: int | None,
        date: dt.date,
        total_tasks: int,
        active_tasks: int,
        completed_tasks: int,
    ) -> UserTaskLoadModel:
        if isinstance(self._repository, UserTaskLoadRepository):
            return await self._repository.upsert_daily_load(
                user_id=user_id,
                project_id=project_id,
                date=date,
                total_tasks=total_tasks,
                active_tasks=active_tasks,
                completed_tasks=completed_tasks,
                commit=False,
            )
        return await self._repository.upsert_daily_load(
            user_id=user_id,
            project_id=project_id,
            date=date,
            total_tasks=total_tasks,
            active_tasks=active_tasks,
            completed_tasks=completed_tasks,
        )

    async def _upsert_summary(
        self,
        summary_repo: AnalyticsSummaryRepository,
        *,
        scope_type: ScopeType,
        scope_id: int,
        metric_key: str,
        metric_value: Decimal,
        period_start: dt.date | None,
        period_end: dt.date | None,
        calculated_at: dt.datetime,
    ) -> None:
        if isinstance(summary_repo, AnalyticsSummaryRepository):
            await summary_repo.upsert_summary(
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
        await summary_repo.upsert_summary(
            scope_type=scope_type,
            scope_id=scope_id,
            metric_key=metric_key,
            metric_value=metric_value,
            period_start=period_start,
            period_end=period_end,
            calculated_at=calculated_at,
        )

    async def _apply_slice_delta(
        self,
        *,
        user_id: int,
        project_id: int | None,
        event_date: dt.date,
        total_delta: int = 0,
        active_delta: int = 0,
        completed_delta: int = 0,
    ) -> UserTaskLoadModel:
        history = await self._repository.get_dynamics(
            user_id=user_id,
            project_id=project_id,
            period_end=event_date,
        )
        latest = history[-1] if history else None

        base_total = latest.total_tasks if latest is not None else 0
        base_active = latest.active_tasks if latest is not None else 0
        base_completed = latest.completed_tasks if latest is not None else 0

        new_active = max(base_active + active_delta, 0)
        new_completed = max(base_completed + completed_delta, 0)
        raw_total = max(base_total + total_delta, 0)
        new_total = max(raw_total, new_active + new_completed)

        return await self._upsert_daily_load(
            user_id=user_id,
            project_id=project_id,
            date=event_date,
            total_tasks=new_total,
            active_tasks=new_active,
            completed_tasks=new_completed,
        )

    async def _apply_user_transition(
        self,
        *,
        user_id: int,
        project_id: int | None,
        event_date: dt.date,
        total_delta: int = 0,
        active_delta: int = 0,
        completed_delta: int = 0,
    ) -> UserTaskLoadModel:
        primary = await self._apply_slice_delta(
            user_id=user_id,
            project_id=project_id,
            event_date=event_date,
            total_delta=total_delta,
            active_delta=active_delta,
            completed_delta=completed_delta,
        )
        if project_id is not None:
            await self._apply_slice_delta(
                user_id=user_id,
                project_id=None,
                event_date=event_date,
                total_delta=total_delta,
                active_delta=active_delta,
                completed_delta=completed_delta,
            )
        return primary

    async def handle_task_created(
        self,
        *,
        user_id: int,
        project_id: int | None = None,
        event_date: dt.datetime | dt.date | str | int | float | None = None,
        is_completed: bool = False,
    ) -> UserTaskLoadModel:
        normalized_date = _normalize_date(event_date)
        return await self._apply_user_transition(
            user_id=user_id,
            project_id=project_id,
            event_date=normalized_date,
            total_delta=1,
            active_delta=0 if is_completed else 1,
            completed_delta=1 if is_completed else 0,
        )

    async def handle_task_assigned(
        self,
        *,
        new_user_id: int | None,
        old_user_id: int | None = None,
        project_id: int | None = None,
        event_date: dt.datetime | dt.date | str | int | float | None = None,
        is_completed: bool = False,
    ) -> tuple[UserTaskLoadModel | None, UserTaskLoadModel | None]:
        if old_user_id is None and new_user_id is None:
            raise ValueError("Task assignment requires old_user_id or new_user_id")
        if old_user_id == new_user_id:
            return None, None

        normalized_date = _normalize_date(event_date)
        old_record: UserTaskLoadModel | None = None
        new_record: UserTaskLoadModel | None = None

        if old_user_id is not None:
            old_record = await self._apply_user_transition(
                user_id=old_user_id,
                project_id=project_id,
                event_date=normalized_date,
                total_delta=-1,
                active_delta=0 if is_completed else -1,
                completed_delta=-1 if is_completed else 0,
            )

        if new_user_id is not None:
            new_record = await self._apply_user_transition(
                user_id=new_user_id,
                project_id=project_id,
                event_date=normalized_date,
                total_delta=1,
                active_delta=0 if is_completed else 1,
                completed_delta=1 if is_completed else 0,
            )

        return old_record, new_record

    async def handle_task_moved(
        self,
        *,
        user_id: int,
        project_id: int | None = None,
        event_date: dt.datetime | dt.date | str | int | float | None = None,
        old_column_id: int | None = None,
        new_column_id: int | None = None,
        was_final: bool | None = None,
        is_final: bool | None = None,
        final_column_ids: Collection[int] | None = None,
    ) -> UserTaskLoadModel | None:
        final_ids = (
            frozenset(final_column_ids) if final_column_ids is not None else self._final_column_ids
        )
        resolved_was_final = (
            was_final
            if was_final is not None
            else (old_column_id in final_ids if old_column_id is not None else False)
        )
        resolved_is_final = (
            is_final
            if is_final is not None
            else (new_column_id in final_ids if new_column_id is not None else False)
        )

        if resolved_was_final == resolved_is_final:
            return None

        normalized_date = _normalize_date(event_date)
        if resolved_is_final:
            return await self.handle_task_completed(
                user_id=user_id,
                project_id=project_id,
                event_date=normalized_date,
            )
        return await self.handle_task_reopened(
            user_id=user_id,
            project_id=project_id,
            event_date=normalized_date,
        )

    async def handle_task_completed(
        self,
        *,
        user_id: int,
        project_id: int | None = None,
        event_date: dt.datetime | dt.date | str | int | float | None = None,
    ) -> UserTaskLoadModel:
        normalized_date = _normalize_date(event_date)
        return await self._apply_user_transition(
            user_id=user_id,
            project_id=project_id,
            event_date=normalized_date,
            total_delta=0,
            active_delta=-1,
            completed_delta=1,
        )

    async def handle_task_reopened(
        self,
        *,
        user_id: int,
        project_id: int | None = None,
        event_date: dt.datetime | dt.date | str | int | float | None = None,
    ) -> UserTaskLoadModel:
        normalized_date = _normalize_date(event_date)
        return await self._apply_user_transition(
            user_id=user_id,
            project_id=project_id,
            event_date=normalized_date,
            total_delta=0,
            active_delta=1,
            completed_delta=-1,
        )

    async def handle_task_deleted(
        self,
        *,
        user_id: int,
        project_id: int | None = None,
        event_date: dt.datetime | dt.date | str | int | float | None = None,
        is_completed: bool = False,
    ) -> UserTaskLoadModel:
        normalized_date = _normalize_date(event_date)
        return await self._apply_user_transition(
            user_id=user_id,
            project_id=project_id,
            event_date=normalized_date,
            total_delta=-1,
            active_delta=0 if is_completed else -1,
            completed_delta=-1 if is_completed else 0,
        )

    async def handle_task_restored(
        self,
        *,
        user_id: int,
        project_id: int | None = None,
        event_date: dt.datetime | dt.date | str | int | float | None = None,
        is_completed: bool = False,
    ) -> UserTaskLoadModel:
        normalized_date = _normalize_date(event_date)
        return await self._apply_user_transition(
            user_id=user_id,
            project_id=project_id,
            event_date=normalized_date,
            total_delta=1,
            active_delta=0 if is_completed else 1,
            completed_delta=1 if is_completed else 0,
        )

    async def handle_project_member_added(
        self,
        *,
        user_id: int,
        project_id: int,
        boards_count: int | None = None,
        board_ids: Collection[int] | None = None,
        is_active_project: bool = True,
        occurred_at: dt.datetime | dt.date | str | int | float | None = None,
        token: str | None = None,
    ) -> UserProjectLoadDto:
        summary_repo = self._require_summary_repository()
        event_dt = _normalize_datetime(occurred_at)

        existing = await summary_repo.get_summary(
            scope_type="user",
            scope_id=user_id,
            period_start=None,
            period_end=None,
        )
        existing_map = {row.metric_key: int(row.metric_value) for row in existing}

        resolved_boards: int
        if not is_active_project:
            resolved_boards = 0
        elif boards_count is not None:
            resolved_boards = max(boards_count, 0)
        elif board_ids is not None:
            resolved_boards = len(set(board_ids))
        elif self._php_client is not None:
            boards = await self._php_client.get_project_boards(project_id, token=token)
            resolved_boards = sum(1 for board in boards if _is_active_entity(board))
        else:
            resolved_boards = max(existing_map.get(f"{_PREFIX_PROJECT_BOARDS}{project_id}", 0), 0)

        membership_val = 1 if is_active_project else 0
        existing_map[f"{_PREFIX_PROJECT_MEMBER}{project_id}"] = membership_val
        existing_map[f"{_PREFIX_PROJECT_BOARDS}{project_id}"] = resolved_boards

        await self._upsert_summary(
            summary_repo,
            scope_type="user",
            scope_id=user_id,
            metric_key=f"{_PREFIX_PROJECT_MEMBER}{project_id}",
            metric_value=Decimal(membership_val),
            period_start=None,
            period_end=None,
            calculated_at=event_dt,
        )
        await self._upsert_summary(
            summary_repo,
            scope_type="user",
            scope_id=user_id,
            metric_key=f"{_PREFIX_PROJECT_BOARDS}{project_id}",
            metric_value=Decimal(resolved_boards),
            period_start=None,
            period_end=None,
            calculated_at=event_dt,
        )

        return await self._recompute_and_persist_project_load(
            summary_repo=summary_repo,
            user_id=user_id,
            metric_map=existing_map,
            calculated_at=event_dt,
        )

    async def handle_board_created(
        self,
        *,
        project_id: int,
        boards_count: int | None = None,
        board_ids: Collection[int] | None = None,
        fallback_user_id: int | None = None,
        occurred_at: dt.datetime | dt.date | str | int | float | None = None,
        token: str | None = None,
    ) -> list[UserProjectLoadDto]:
        summary_repo = self._require_summary_repository()
        event_dt = _normalize_datetime(occurred_at)

        resolved_boards: int | None = None
        if boards_count is not None:
            resolved_boards = max(boards_count, 0)
        elif board_ids is not None:
            resolved_boards = len(set(board_ids))
        elif self._php_client is not None:
            boards = await self._php_client.get_project_boards(project_id, token=token)
            resolved_boards = sum(1 for board in boards if _is_active_entity(board))

        member_ids: set[int] = set()
        if self._php_client is not None:
            try:
                members = await self._php_client.get_project_members(project_id, token=token)
            except PHPNotFoundError:
                members = []
            for member in members:
                if not _is_active_entity(member):
                    continue
                uid = _extract_member_user_id(member)
                if uid is not None and uid > 0:
                    member_ids.add(uid)

        session = self._get_async_session()
        if session is not None:
            stmt = select(AnalyticsSummaryModel.scope_id).where(
                AnalyticsSummaryModel.scope_type == "user",
                AnalyticsSummaryModel.period_start.is_(None),
                AnalyticsSummaryModel.period_end.is_(None),
                AnalyticsSummaryModel.metric_key == f"{_PREFIX_PROJECT_MEMBER}{project_id}",
                AnalyticsSummaryModel.metric_value > 0,
            )
            for uid_val in (await session.scalars(stmt)).all():
                uid_int = int(uid_val)
                if uid_int > 0:
                    member_ids.add(uid_int)

        if not member_ids and fallback_user_id is not None and fallback_user_id > 0:
            member_ids.add(fallback_user_id)

        results: list[UserProjectLoadDto] = []
        for uid in sorted(member_ids):
            target_boards = resolved_boards
            if target_boards is None:
                existing = await summary_repo.get_summary(
                    scope_type="user",
                    scope_id=uid,
                    period_start=None,
                    period_end=None,
                )
                existing_map = {row.metric_key: int(row.metric_value) for row in existing}
                target_boards = (
                    max(existing_map.get(f"{_PREFIX_PROJECT_BOARDS}{project_id}", 0), 0) + 1
                )
            dto = await self.handle_project_member_added(
                user_id=uid,
                project_id=project_id,
                boards_count=target_boards,
                is_active_project=True,
                occurred_at=event_dt,
                token=token,
            )
            results.append(dto)
        return results

    async def handle_project_member_removed(
        self,
        *,
        user_id: int,
        project_id: int,
        occurred_at: dt.datetime | dt.date | str | int | float | None = None,
    ) -> UserProjectLoadDto:
        summary_repo = self._require_summary_repository()
        event_dt = _normalize_datetime(occurred_at)

        existing = await summary_repo.get_summary(
            scope_type="user",
            scope_id=user_id,
            period_start=None,
            period_end=None,
        )
        existing_map = {row.metric_key: int(row.metric_value) for row in existing}
        existing_map[f"{_PREFIX_PROJECT_MEMBER}{project_id}"] = 0
        existing_map[f"{_PREFIX_PROJECT_BOARDS}{project_id}"] = 0

        await self._upsert_summary(
            summary_repo,
            scope_type="user",
            scope_id=user_id,
            metric_key=f"{_PREFIX_PROJECT_MEMBER}{project_id}",
            metric_value=Decimal("0"),
            period_start=None,
            period_end=None,
            calculated_at=event_dt,
        )
        await self._upsert_summary(
            summary_repo,
            scope_type="user",
            scope_id=user_id,
            metric_key=f"{_PREFIX_PROJECT_BOARDS}{project_id}",
            metric_value=Decimal("0"),
            period_start=None,
            period_end=None,
            calculated_at=event_dt,
        )

        return await self._recompute_and_persist_project_load(
            summary_repo=summary_repo,
            user_id=user_id,
            metric_map=existing_map,
            calculated_at=event_dt,
        )

    async def handle_company_member_added(
        self,
        *,
        user_id: int,
        company_id: int,
        role: str | None = None,
        role_id: int | None = None,
        occurred_at: dt.datetime | dt.date | str | int | float | None = None,
        token: str | None = None,
    ) -> UserCompanyMembershipDto:
        summary_repo = self._require_summary_repository()
        event_dt = _normalize_datetime(occurred_at)

        resolved_role = role
        if not resolved_role and role_id is not None:
            if self._php_client is not None:
                role_data = await self._php_client.get_role(role_id, token=token)
                resolved_role = _extract_str(role_data, "name", "code", "slug", "title")
            if not resolved_role:
                resolved_role = f"role_{role_id}"
        role_slug = _normalize_role(resolved_role)

        existing = await summary_repo.get_summary(
            scope_type="user",
            scope_id=user_id,
            period_start=None,
            period_end=None,
        )
        existing_map = {row.metric_key: int(row.metric_value) for row in existing}

        company_prefix = f"{_PREFIX_COMPANY_MEMBER}{company_id}."
        target_key = f"{company_prefix}{role_slug}"

        for key, value in list(existing_map.items()):
            if key.startswith(company_prefix) and key != target_key and value > 0:
                existing_map[key] = 0
                await self._upsert_summary(
                    summary_repo,
                    scope_type="user",
                    scope_id=user_id,
                    metric_key=key,
                    metric_value=Decimal("0"),
                    period_start=None,
                    period_end=None,
                    calculated_at=event_dt,
                )

        existing_map[target_key] = 1
        await self._upsert_summary(
            summary_repo,
            scope_type="user",
            scope_id=user_id,
            metric_key=target_key,
            metric_value=Decimal("1"),
            period_start=None,
            period_end=None,
            calculated_at=event_dt,
        )

        return await self._recompute_and_persist_company_membership(
            summary_repo=summary_repo,
            user_id=user_id,
            metric_map=existing_map,
            calculated_at=event_dt,
        )

    async def handle_company_member_removed(
        self,
        *,
        user_id: int,
        company_id: int,
        occurred_at: dt.datetime | dt.date | str | int | float | None = None,
    ) -> UserCompanyMembershipDto:
        summary_repo = self._require_summary_repository()
        event_dt = _normalize_datetime(occurred_at)

        existing = await summary_repo.get_summary(
            scope_type="user",
            scope_id=user_id,
            period_start=None,
            period_end=None,
        )
        existing_map = {row.metric_key: int(row.metric_value) for row in existing}

        company_prefix = f"{_PREFIX_COMPANY_MEMBER}{company_id}."
        for key, value in list(existing_map.items()):
            if key.startswith(company_prefix) and value > 0:
                existing_map[key] = 0
                await self._upsert_summary(
                    summary_repo,
                    scope_type="user",
                    scope_id=user_id,
                    metric_key=key,
                    metric_value=Decimal("0"),
                    period_start=None,
                    period_end=None,
                    calculated_at=event_dt,
                )

        return await self._recompute_and_persist_company_membership(
            summary_repo=summary_repo,
            user_id=user_id,
            metric_map=existing_map,
            calculated_at=event_dt,
        )

    async def _is_event_processed(self, event_id: str) -> bool:
        if self._summary_repository is None:
            return False
        metric_key, bucket_id = _dedup_key_and_bucket(event_id)
        rows = await self._summary_repository.get_summary(
            scope_type="system",
            scope_id=bucket_id,
            period_start=_DEDUP_MARKER_DATE,
            period_end=_DEDUP_MARKER_DATE,
        )
        return any(row.metric_key == metric_key for row in rows)

    async def _mark_event_processed(
        self,
        event_id: str,
        occurred_at: dt.datetime,
    ) -> None:
        if self._summary_repository is None:
            return
        metric_key, bucket_id = _dedup_key_and_bucket(event_id)
        await self._upsert_summary(
            self._summary_repository,
            scope_type="system",
            scope_id=bucket_id,
            metric_key=metric_key,
            metric_value=Decimal("1"),
            period_start=_DEDUP_MARKER_DATE,
            period_end=_DEDUP_MARKER_DATE,
            calculated_at=occurred_at,
        )

    async def _handle_event_in_transaction(
        self,
        payload: Mapping[str, Any],
        *,
        event_id: str | None,
        metadata: Mapping[str, Any] | None,
    ) -> None:
        if event_id is not None and await self._is_event_processed(event_id):
            return

        await self._handle_event_body(payload)

        if event_id is not None:
            event_dt = _extract_event_timestamp(
                dict(payload), metadata=dict(metadata) if metadata is not None else None
            )
            await self._mark_event_processed(event_id, event_dt)

    async def handle_event(self, payload: Mapping[str, Any]) -> None:
        metadata: dict[str, Any] = _extract_metadata_dict(payload)
        event_id = _extract_event_id(payload, metadata=metadata)

        session = self._get_async_session()
        if session is not None:
            async with session.begin_nested():
                await self._handle_event_in_transaction(
                    payload,
                    event_id=event_id,
                    metadata=metadata,
                )
            return

        await self._handle_event_in_transaction(
            payload,
            event_id=event_id,
            metadata=metadata,
        )

    async def _handle_event_body(self, payload: Mapping[str, Any]) -> None:
        raw_event = payload.get("event_type") or payload.get("action_type") or payload.get("event")
        if not isinstance(raw_event, str) or not raw_event:
            raise ValueError("Missing required field: event_type")

        metadata: dict[str, Any] = _extract_metadata_dict(payload)
        event_dt = _extract_event_timestamp(payload, metadata=metadata)
        event_date = event_dt.date()
        project_id: int | None
        token = (
            _extract_str(
                payload,
                "token",
                "access_token",
                "accessToken",
                "auth_token",
                "authToken",
                metadata=metadata,
            )
            or os.getenv("PHP_API_TOKEN")
            or None
        )

        if raw_event in _REBUILD_EVENTS:
            return

        if raw_event in _BOARD_CREATED_EVENTS:
            project_id = _require_int(
                payload,
                "project_id",
                "project_id",
                "projectId",
                metadata=metadata,
            )
            boards_count = _extract_int(
                payload,
                "boards_count",
                "boardsCount",
                "accessible_boards_count",
                "accessibleBoardsCount",
                metadata=metadata,
            )
            board_ids = _extract_int_list(
                payload, "board_ids", "boardIds", "boards", metadata=metadata
            )
            fallback_uid = _extract_int(
                payload,
                "user_id",
                "userId",
                "created_by",
                "createdBy",
                metadata=metadata,
            )
            await self.handle_board_created(
                project_id=project_id,
                boards_count=boards_count,
                board_ids=board_ids,
                fallback_user_id=fallback_uid,
                occurred_at=event_dt,
                token=token,
            )
            return

        if raw_event in _COMPANY_CREATED_EVENTS:
            user_id = _require_int(
                payload,
                "user_id",
                "owner_id",
                "ownerId",
                "user_id",
                "userId",
                metadata=metadata,
            )
            entity_type = payload.get("entity_type") or payload.get("entityType")
            is_company_entity = (
                isinstance(entity_type, str) and entity_type.strip().lower() == "company"
            )
            company_keys = (
                ("company_id", "companyId", "entity_id", "entityId")
                if is_company_entity
                else ("company_id", "companyId")
            )
            company_id = _require_int(
                payload,
                "company_id",
                *company_keys,
                metadata=metadata,
            )
            role_name = _extract_str(
                payload,
                "role",
                "role_name",
                "roleName",
                metadata=metadata,
            )
            role_id = _extract_int(
                payload,
                "role_id",
                "roleId",
                metadata=metadata,
            )
            await self.handle_company_member_added(
                user_id=user_id,
                company_id=company_id,
                role=role_name or ("owner" if role_id is None else None),
                role_id=role_id,
                occurred_at=event_dt,
                token=token,
            )
            return

        if raw_event in _PROJECT_MEMBER_ADDED_EVENTS:
            member_from_meta = _extract_int_from_mapping(
                metadata,
                "member_user_id",
                "memberUserId",
                "target_user_id",
                "targetUserId",
                "user_id",
                "userId",
            )
            user_id = (
                member_from_meta
                if member_from_meta is not None
                else _require_int(
                    payload,
                    "user_id",
                    "member_user_id",
                    "memberUserId",
                    "target_user_id",
                    "targetUserId",
                    "owner_id",
                    "ownerId",
                    "user_id",
                    "userId",
                    metadata=metadata,
                )
            )
            entity_type = payload.get("entity_type") or payload.get("entityType")
            is_project_entity = (
                isinstance(entity_type, str) and entity_type.strip().lower() == "project"
            )
            project_keys = (
                ("project_id", "projectId", "entity_id", "entityId")
                if is_project_entity
                else ("project_id", "projectId")
            )
            project_id = _require_int(
                payload,
                "project_id",
                *project_keys,
                metadata=metadata,
            )
            boards_count = _extract_int(
                payload,
                "boards_count",
                "boardsCount",
                "accessible_boards_count",
                "accessibleBoardsCount",
                metadata=metadata,
            )
            board_ids = _extract_int_list(
                payload, "board_ids", "boardIds", "boards", metadata=metadata
            )
            is_active = _extract_bool(
                payload,
                "is_active",
                "isActive",
                "is_active_project",
                "isActiveProject",
                metadata=metadata,
            )
            await self.handle_project_member_added(
                user_id=user_id,
                project_id=project_id,
                boards_count=boards_count,
                board_ids=board_ids,
                is_active_project=True if is_active is None else is_active,
                occurred_at=event_dt,
                token=token,
            )
            return

        if raw_event in _PROJECT_MEMBER_REMOVED_EVENTS:
            member_from_meta = _extract_int_from_mapping(
                metadata,
                "member_user_id",
                "memberUserId",
                "target_user_id",
                "targetUserId",
                "user_id",
                "userId",
            )
            user_id = (
                member_from_meta
                if member_from_meta is not None
                else _require_int(
                    payload,
                    "user_id",
                    "member_user_id",
                    "memberUserId",
                    "target_user_id",
                    "targetUserId",
                    "user_id",
                    "userId",
                    metadata=metadata,
                )
            )
            project_id = _require_int(
                payload,
                "project_id",
                "project_id",
                "projectId",
                metadata=metadata,
            )
            await self.handle_project_member_removed(
                user_id=user_id,
                project_id=project_id,
                occurred_at=event_dt,
            )
            return

        if raw_event in _COMPANY_MEMBER_ADDED_EVENTS:
            user_id = _require_int(
                payload,
                "user_id",
                "member_user_id",
                "memberUserId",
                "target_user_id",
                "targetUserId",
                "user_id",
                "userId",
                metadata=metadata,
            )
            company_id = _require_int(
                payload,
                "company_id",
                "company_id",
                "companyId",
                metadata=metadata,
            )
            role_name = _extract_str(
                payload,
                "role",
                "role_name",
                "roleName",
                "new_role",
                "newRole",
                metadata=metadata,
            )
            role_id = _extract_int(
                payload,
                "role_id",
                "roleId",
                "new_role_id",
                "newRoleId",
                metadata=metadata,
            )
            await self.handle_company_member_added(
                user_id=user_id,
                company_id=company_id,
                role=role_name,
                role_id=role_id,
                occurred_at=event_dt,
                token=token,
            )
            return

        if raw_event in _COMPANY_MEMBER_REMOVED_EVENTS:
            user_id = _require_int(
                payload,
                "user_id",
                "member_user_id",
                "memberUserId",
                "target_user_id",
                "targetUserId",
                "user_id",
                "userId",
                metadata=metadata,
            )
            company_id = _require_int(
                payload,
                "company_id",
                "company_id",
                "companyId",
                metadata=metadata,
            )
            await self.handle_company_member_removed(
                user_id=user_id,
                company_id=company_id,
                occurred_at=event_dt,
            )
            return

        project_id = _extract_int(payload, "project_id", "projectId", metadata=metadata)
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
            if raw_event == "TaskCreated" or _has_explicit_assignee_key(payload, metadata):
                created_assignee = _extract_int(
                    payload,
                    *_EXPLICIT_ASSIGNEE_KEYS,
                    metadata=metadata,
                )
                if created_assignee is None or created_assignee <= 0:
                    return
                user_id = created_assignee
            else:
                user_id = _require_int(
                    payload,
                    "assignee_id or user_id",
                    *_EXPLICIT_ASSIGNEE_KEYS,
                    "user_id",
                    "userId",
                    metadata=metadata,
                )
            await self.handle_task_created(
                user_id=user_id,
                project_id=project_id,
                event_date=event_date,
                is_completed=is_completed,
            )
            return

        if raw_event in _ASSIGNED_EVENTS:
            old_user_id = _extract_int(
                payload,
                "old_assignee_id",
                "oldAssigneeId",
                "previous_assignee_id",
                "previousAssigneeId",
                "old_executor_id",
                "oldExecutorId",
                "old_user_id",
                "oldUserId",
                metadata=metadata,
            )
            new_user_id = _extract_int(
                payload,
                "new_assignee_id",
                "newAssigneeId",
                "assignee_id",
                "assigneeId",
                "assigned_to",
                "assignedTo",
                "new_executor_id",
                "newExecutorId",
                "executor_id",
                "executorId",
                metadata=metadata,
            )
            if new_user_id is None and old_user_id is None:
                new_user_id = _extract_int(payload, "user_id", "userId", metadata=metadata)
            await self.handle_task_assigned(
                old_user_id=old_user_id,
                new_user_id=new_user_id,
                project_id=project_id,
                event_date=event_date,
                is_completed=is_completed,
            )
            return

        if raw_event in _MOVED_EVENTS:
            if _has_explicit_assignee_key(payload, metadata):
                moved_uid = _extract_int(payload, *_EXPLICIT_ASSIGNEE_KEYS, metadata=metadata)
                if moved_uid is None or moved_uid <= 0:
                    return
                user_id = moved_uid
            else:
                user_id = _require_int(
                    payload,
                    "assignee_id or user_id",
                    *_EXPLICIT_ASSIGNEE_KEYS,
                    "user_id",
                    "userId",
                    metadata=metadata,
                )
            old_column_id = _extract_int(
                payload,
                "old_column_id",
                "oldColumnId",
                "from_column_id",
                "fromColumnId",
                metadata=metadata,
            )
            new_column_id = _extract_int(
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
            if user_id > 0:
                await self.handle_task_moved(
                    user_id=user_id,
                    project_id=project_id,
                    event_date=event_date,
                    old_column_id=old_column_id,
                    new_column_id=new_column_id,
                    was_final=was_final,
                    is_final=is_final,
                )
            return

        if raw_event in _COMPLETED_EVENTS:
            user_id = _require_int(
                payload,
                "assignee_id or user_id",
                "assignee_id",
                "assigneeId",
                "executor_id",
                "executorId",
                "user_id",
                "userId",
                metadata=metadata,
            )
            await self.handle_task_completed(
                user_id=user_id,
                project_id=project_id,
                event_date=event_date,
            )
            return

        if raw_event in _REOPENED_EVENTS:
            user_id = _require_int(
                payload,
                "assignee_id or user_id",
                "assignee_id",
                "assigneeId",
                "executor_id",
                "executorId",
                "user_id",
                "userId",
                metadata=metadata,
            )
            await self.handle_task_reopened(
                user_id=user_id,
                project_id=project_id,
                event_date=event_date,
            )
            return

        if raw_event in _DELETED_EVENTS:
            if _has_explicit_assignee_key(payload, metadata):
                deleted_uid = _extract_int(payload, *_EXPLICIT_ASSIGNEE_KEYS, metadata=metadata)
                if deleted_uid is None or deleted_uid <= 0:
                    return
                user_id = deleted_uid
            else:
                user_id = _require_int(
                    payload,
                    "assignee_id or user_id",
                    *_EXPLICIT_ASSIGNEE_KEYS,
                    "user_id",
                    "userId",
                    metadata=metadata,
                )
            await self.handle_task_deleted(
                user_id=user_id,
                project_id=project_id,
                event_date=event_date,
                is_completed=is_completed,
            )
            return

        if raw_event in _RESTORED_EVENTS:
            if _has_explicit_assignee_key(payload, metadata):
                restored_uid = _extract_int(payload, *_EXPLICIT_ASSIGNEE_KEYS, metadata=metadata)
                if restored_uid is None or restored_uid <= 0:
                    return
                user_id = restored_uid
            else:
                user_id = _require_int(
                    payload,
                    "assignee_id or user_id",
                    *_EXPLICIT_ASSIGNEE_KEYS,
                    "user_id",
                    "userId",
                    metadata=metadata,
                )
            await self.handle_task_restored(
                user_id=user_id,
                project_id=project_id,
                event_date=event_date,
                is_completed=is_completed,
            )
            return

        if raw_event in _UPDATED_EVENTS:
            old_user_id = _extract_int(
                payload,
                "old_assignee_id",
                "oldAssigneeId",
                "previous_assignee_id",
                "previousAssigneeId",
                metadata=metadata,
            )
            new_user_id = _extract_int(
                payload,
                "new_assignee_id",
                "newAssigneeId",
                "assignee_id",
                "assigneeId",
                metadata=metadata,
            )
            if old_user_id is not None or new_user_id is not None:
                if old_user_id != new_user_id:
                    await self.handle_task_assigned(
                        old_user_id=old_user_id,
                        new_user_id=new_user_id,
                        project_id=project_id,
                        event_date=event_date,
                        is_completed=is_completed,
                    )
            return

        raise ValueError(f"Unsupported task_load event: {raw_event}")

    async def calculate_daily_dynamics(
        self,
        user_id: int,
        *,
        project_id: int | None = None,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
    ) -> list[DailyLoadPointDto]:
        _validate_date_period(period_start, period_end)
        rows = await self._repository.get_dynamics(
            user_id=user_id,
            project_id=project_id,
            period_start=period_start,
            period_end=period_end,
        )
        return [
            DailyLoadPointDto(
                date=row.date,
                total_tasks=row.total_tasks,
                active_tasks=row.active_tasks,
                completed_tasks=row.completed_tasks,
            )
            for row in rows
        ]

    async def calculate_weekly_dynamics(
        self,
        user_id: int,
        *,
        project_id: int | None = None,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
    ) -> list[WeeklyLoadPointDto]:
        daily = await self.calculate_daily_dynamics(
            user_id,
            project_id=project_id,
            period_start=period_start,
            period_end=period_end,
        )
        if not daily:
            return []

        buckets: dict[dt.date, list[DailyLoadPointDto]] = defaultdict(list)
        for point in daily:
            week_start = point.date - dt.timedelta(days=point.date.weekday())
            buckets[week_start].append(point)

        result: list[WeeklyLoadPointDto] = []
        for week_start in sorted(buckets.keys()):
            points = buckets[week_start]
            count = len(points)
            iso_cal = week_start.isocalendar()
            last_point = points[-1]
            result.append(
                WeeklyLoadPointDto(
                    week_start=week_start,
                    week_end=week_start + dt.timedelta(days=6),
                    iso_year=int(iso_cal.year),
                    iso_week=int(iso_cal.week),
                    avg_total_tasks=round(sum(p.total_tasks for p in points) / count, 2),
                    avg_active_tasks=round(sum(p.active_tasks for p in points) / count, 2),
                    avg_completed_tasks=round(sum(p.completed_tasks for p in points) / count, 2),
                    max_active_tasks=max(p.active_tasks for p in points),
                    last_total_tasks=last_point.total_tasks,
                    last_active_tasks=last_point.active_tasks,
                    last_completed_tasks=last_point.completed_tasks,
                    days_count=count,
                )
            )
        return result

    async def calculate_average_load(
        self,
        user_id: int,
        *,
        project_id: int | None = None,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
    ) -> AverageLoadDto:
        _validate_date_period(period_start, period_end)
        avg = await self._repository.get_average_load(
            user_id=user_id,
            project_id=project_id,
            period_start=period_start,
            period_end=period_end,
        )
        return AverageLoadDto(
            user_id=user_id,
            project_id=project_id,
            period_start=period_start,
            period_end=period_end,
            avg_total_tasks=round(avg.avg_total_tasks, 2),
            avg_active_tasks=round(avg.avg_active_tasks, 2),
            avg_completed_tasks=round(avg.avg_completed_tasks, 2),
            days_count=avg.days_count,
        )

    async def calculate_dynamics(
        self,
        user_id: int,
        *,
        project_id: int | None = None,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
        granularity: Granularity = "day",
    ) -> TaskLoadDynamicsDto:
        if granularity not in ("day", "week"):
            raise ValueError(f"Unsupported granularity: {granularity}")
        _validate_date_period(period_start, period_end)

        daily = await self.calculate_daily_dynamics(
            user_id,
            project_id=project_id,
            period_start=period_start,
            period_end=period_end,
        )
        weekly: list[WeeklyLoadPointDto] = []
        if granularity == "week":
            weekly = await self.calculate_weekly_dynamics(
                user_id,
                project_id=project_id,
                period_start=period_start,
                period_end=period_end,
            )
        average = await self.calculate_average_load(
            user_id,
            project_id=project_id,
            period_start=period_start,
            period_end=period_end,
        )
        return TaskLoadDynamicsDto(
            user_id=user_id,
            project_id=project_id,
            granularity=granularity,
            period_start=period_start,
            period_end=period_end,
            daily=daily,
            weekly=weekly,
            average=average,
        )

    async def calculate_user_project_load(self, user_id: int) -> UserProjectLoadDto:
        summary_repo = self._require_summary_repository()
        rows = await summary_repo.get_summary(
            scope_type="user",
            scope_id=user_id,
            period_start=None,
            period_end=None,
        )
        metric_map = {row.metric_key: int(row.metric_value) for row in rows}
        return self._build_project_load_dto(user_id=user_id, metric_map=metric_map)

    async def calculate_user_company_membership(self, user_id: int) -> UserCompanyMembershipDto:
        summary_repo = self._require_summary_repository()
        rows = await summary_repo.get_summary(
            scope_type="user",
            scope_id=user_id,
            period_start=None,
            period_end=None,
        )
        metric_map = {row.metric_key: int(row.metric_value) for row in rows}
        return self._build_company_membership_dto(user_id=user_id, metric_map=metric_map)

    async def calculate_project_load_from_php(
        self,
        user_id: int,
        project_ids: Collection[int],
        *,
        token: str | None = None,
        persist: bool = False,
    ) -> UserProjectLoadDto:
        if self._php_client is None:
            raise RuntimeError("php_client is required for calculate_project_load_from_php")

        project_records: list[dict[str, Any]] = []
        for project_id in sorted(set(project_ids)):
            project = await self._php_client.get_project(project_id, token=token)
            if not _is_active_entity(project):
                if persist:
                    await self.handle_project_member_removed(
                        user_id=user_id,
                        project_id=project_id,
                    )
                continue

            members = await self._php_client.get_project_members(project_id, token=token)
            is_member = any(
                _extract_member_user_id(member) == user_id and _is_active_entity(member)
                for member in members
            )
            if not is_member:
                if persist:
                    await self.handle_project_member_removed(
                        user_id=user_id,
                        project_id=project_id,
                    )
                continue

            boards = await self._php_client.get_project_boards(project_id, token=token)
            active_boards = [board for board in boards if _is_active_entity(board)]
            project_records.append(
                {
                    "id": project_id,
                    "is_active": True,
                    "boards_count": len(active_boards),
                }
            )
            if persist:
                await self.handle_project_member_added(
                    user_id=user_id,
                    project_id=project_id,
                    boards_count=len(active_boards),
                    is_active_project=True,
                )

        return self.compute_project_load(user_id=user_id, projects=project_records)

    async def calculate_company_membership_from_php(
        self,
        user_id: int,
        company_ids: Collection[int],
        *,
        token: str | None = None,
        persist: bool = False,
    ) -> UserCompanyMembershipDto:
        if self._php_client is None:
            raise RuntimeError("php_client is required for calculate_company_membership_from_php")

        memberships: list[dict[str, Any]] = []
        for company_id in sorted(set(company_ids)):
            members = await self._php_client.get_company_members(company_id, token=token)
            matched = next(
                (
                    member
                    for member in members
                    if _extract_member_user_id(member) == user_id and _is_active_entity(member)
                ),
                None,
            )
            if matched is None:
                if persist:
                    await self.handle_company_member_removed(
                        user_id=user_id,
                        company_id=company_id,
                    )
                continue

            role_name, role_id = _extract_member_role(matched)
            if not role_name and role_id is not None:
                role_data = await self._php_client.get_role(role_id, token=token)
                role_name = _extract_str(role_data, "name", "code", "slug", "title")
            normalized_role = _normalize_role(
                role_name or (f"role_{role_id}" if role_id is not None else None)
            )
            memberships.append({"company_id": company_id, "role": normalized_role})
            if persist:
                await self.handle_company_member_added(
                    user_id=user_id,
                    company_id=company_id,
                    role=normalized_role,
                )

        return self.compute_company_membership(user_id=user_id, memberships=memberships)

    @staticmethod
    def compute_project_load(
        user_id: int,
        projects: Sequence[Mapping[str, Any]],
    ) -> UserProjectLoadDto:
        boards_by_project: dict[int, int] = {}
        for project in projects:
            if not _is_active_entity(project):
                continue
            project_id = _extract_int_from_mapping(project, "id", "project_id", "projectId")
            if project_id is None:
                continue

            boards_count = _extract_int_from_mapping(project, "boards_count", "boardsCount")
            if boards_count is None:
                raw_boards = project.get("boards")
                if isinstance(raw_boards, (list, tuple, set)):
                    boards_count = sum(
                        1
                        for item in raw_boards
                        if not isinstance(item, Mapping) or _is_active_entity(item)
                    )
                else:
                    boards_count = 0
            boards_by_project[project_id] = max(boards_count, 0)

        sorted_ids = tuple(sorted(boards_by_project.keys()))
        return UserProjectLoadDto(
            user_id=user_id,
            active_projects_count=len(sorted_ids),
            accessible_boards_count=sum(boards_by_project.values()),
            project_ids=sorted_ids,
            boards_by_project={pid: boards_by_project[pid] for pid in sorted_ids},
        )

    @staticmethod
    def compute_company_membership(
        user_id: int,
        memberships: Sequence[Mapping[str, Any]],
    ) -> UserCompanyMembershipDto:
        company_roles: dict[int, str] = {}
        for item in memberships:
            if not _is_active_entity(item):
                continue
            company_id = _extract_int_from_mapping(item, "company_id", "companyId", "id")
            if company_id is None:
                continue
            role_name, role_id = _extract_member_role(item)
            raw_role = role_name or (f"role_{role_id}" if role_id is not None else None)
            company_roles[company_id] = _normalize_role(raw_role)

        role_counts: dict[str, int] = defaultdict(int)
        for role in company_roles.values():
            role_counts[role] += 1

        return UserCompanyMembershipDto(
            user_id=user_id,
            companies_count=len(company_roles),
            role_distribution=dict(sorted(role_counts.items())),
            company_roles=dict(sorted(company_roles.items())),
        )

    async def _recompute_and_persist_project_load(
        self,
        *,
        summary_repo: AnalyticsSummaryRepository,
        user_id: int,
        metric_map: dict[str, int],
        calculated_at: dt.datetime,
    ) -> UserProjectLoadDto:
        dto = self._build_project_load_dto(user_id=user_id, metric_map=metric_map)
        await self._upsert_summary(
            summary_repo,
            scope_type="user",
            scope_id=user_id,
            metric_key=_METRIC_ACTIVE_PROJECTS,
            metric_value=Decimal(dto.active_projects_count),
            period_start=None,
            period_end=None,
            calculated_at=calculated_at,
        )
        await self._upsert_summary(
            summary_repo,
            scope_type="user",
            scope_id=user_id,
            metric_key=_METRIC_ACCESSIBLE_BOARDS,
            metric_value=Decimal(dto.accessible_boards_count),
            period_start=None,
            period_end=None,
            calculated_at=calculated_at,
        )
        return dto

    async def _recompute_and_persist_company_membership(
        self,
        *,
        summary_repo: AnalyticsSummaryRepository,
        user_id: int,
        metric_map: dict[str, int],
        calculated_at: dt.datetime,
    ) -> UserCompanyMembershipDto:
        dto = self._build_company_membership_dto(user_id=user_id, metric_map=metric_map)

        await self._upsert_summary(
            summary_repo,
            scope_type="user",
            scope_id=user_id,
            metric_key=_METRIC_COMPANIES_COUNT,
            metric_value=Decimal(dto.companies_count),
            period_start=None,
            period_end=None,
            calculated_at=calculated_at,
        )

        all_roles: set[str] = set(dto.role_distribution.keys())
        for key in metric_map:
            if key.startswith(_PREFIX_COMPANY_ROLE):
                all_roles.add(key[len(_PREFIX_COMPANY_ROLE) :])

        for role in sorted(all_roles):
            await self._upsert_summary(
                summary_repo,
                scope_type="user",
                scope_id=user_id,
                metric_key=f"{_PREFIX_COMPANY_ROLE}{role}",
                metric_value=Decimal(dto.role_distribution.get(role, 0)),
                period_start=None,
                period_end=None,
                calculated_at=calculated_at,
            )

        return dto

    @staticmethod
    def _build_project_load_dto(
        *,
        user_id: int,
        metric_map: Mapping[str, int],
    ) -> UserProjectLoadDto:
        has_project_markers = any(k.startswith(_PREFIX_PROJECT_MEMBER) for k in metric_map)
        if not has_project_markers:
            return UserProjectLoadDto(
                user_id=user_id,
                active_projects_count=max(metric_map.get(_METRIC_ACTIVE_PROJECTS, 0), 0),
                accessible_boards_count=max(metric_map.get(_METRIC_ACCESSIBLE_BOARDS, 0), 0),
            )

        boards_by_project: dict[int, int] = {}
        for key, value in metric_map.items():
            if not key.startswith(_PREFIX_PROJECT_MEMBER) or value <= 0:
                continue
            raw_pid = key[len(_PREFIX_PROJECT_MEMBER) :]
            if raw_pid.isdigit():
                pid = int(raw_pid)
                boards_by_project[pid] = max(metric_map.get(f"{_PREFIX_PROJECT_BOARDS}{pid}", 0), 0)

        sorted_ids = tuple(sorted(boards_by_project.keys()))
        return UserProjectLoadDto(
            user_id=user_id,
            active_projects_count=len(sorted_ids),
            accessible_boards_count=sum(boards_by_project.values()),
            project_ids=sorted_ids,
            boards_by_project={pid: boards_by_project[pid] for pid in sorted_ids},
        )

    @staticmethod
    def _build_company_membership_dto(
        *,
        user_id: int,
        metric_map: Mapping[str, int],
    ) -> UserCompanyMembershipDto:
        has_company_markers = any(k.startswith(_PREFIX_COMPANY_MEMBER) for k in metric_map)
        if not has_company_markers:
            role_dist = {
                key[len(_PREFIX_COMPANY_ROLE) :]: value
                for key, value in sorted(metric_map.items())
                if key.startswith(_PREFIX_COMPANY_ROLE) and value > 0
            }
            return UserCompanyMembershipDto(
                user_id=user_id,
                companies_count=max(metric_map.get(_METRIC_COMPANIES_COUNT, 0), 0),
                role_distribution=role_dist,
            )

        company_roles: dict[int, str] = {}
        for key, value in metric_map.items():
            if not key.startswith(_PREFIX_COMPANY_MEMBER) or value <= 0:
                continue
            rest = key[len(_PREFIX_COMPANY_MEMBER) :]
            parts = rest.split(".", 1)
            if len(parts) == 2 and parts[0].isdigit() and parts[1]:
                company_roles[int(parts[0])] = parts[1]

        role_counts: dict[str, int] = defaultdict(int)
        for role in company_roles.values():
            role_counts[role] += 1

        return UserCompanyMembershipDto(
            user_id=user_id,
            companies_count=len(company_roles),
            role_distribution=dict(sorted(role_counts.items())),
            company_roles=dict(sorted(company_roles.items())),
        )
