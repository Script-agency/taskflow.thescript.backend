from __future__ import annotations

import asyncio
import calendar
import datetime as dt
import hashlib
import json
import logging
import os
import random
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.calculators.summary import SummaryCalculator
from app.calculators.task_load import TaskLoadCalculator
from app.config import settings
from app.infrastructure.db import AnalyticsSummaryModel, TaskDwellTimeModel
from app.infrastructure.php_client import PHPClient, PHPClientError
from app.infrastructure.redis_client import RedisClient
from app.infrastructure.repositories import (
    ActionLogRepository,
    AnalyticsSummaryRepository,
    KtuRepository,
    TaskDwellTimeRepository,
    UserTaskLoadRepository,
)

logger = logging.getLogger(__name__)

CalculatorHandler = Callable[[dict[str, Any]], Awaitable[None]]

_TASK_CREATED_ALIASES = ("task_created", "task.created", "TaskCreated", "TaskCreatedEvent")
_TASK_UPDATED_ALIASES = ("task_updated", "task.updated", "TaskUpdated", "TaskUpdatedEvent")
_TASK_MOVED_ALIASES = (
    "task_moved",
    "task.moved",
    "TaskMovedToColumn",
    "TaskMovedToColumnEvent",
)
_TASK_COMPLETED_ALIASES = (
    "task_completed",
    "task.completed",
    "TaskCompleted",
    "TaskCompletedEvent",
)
_TASK_REOPENED_ALIASES = (
    "task_reopened",
    "task.reopened",
    "TaskReopened",
    "TaskReopenedEvent",
)
_TASK_DELETED_ALIASES = (
    "task_deleted",
    "task_soft_deleted",
    "task.deleted",
    "TaskDeleted",
    "TaskDeletedEvent",
    "TaskSoftDeleted",
    "TaskSoftDeletedEvent",
)
_TASK_RESTORED_ALIASES = (
    "task_restored",
    "task.restored",
    "TaskRestored",
    "TaskRestoredEvent",
)
_TASK_ASSIGNED_ALIASES = (
    "task_assigned",
    "task_reassigned",
    "task_assignee_changed",
    "task.assigned",
    "task.reassigned",
    "TaskAssigned",
    "TaskAssignedEvent",
    "TaskReassigned",
    "TaskReassignedEvent",
)
_PROJECT_MEMBER_ADDED_ALIASES = (
    "project_member_added",
    "project.member_added",
    "project.member.added",
    "ProjectMemberAdded",
    "ProjectMemberAddedEvent",
)
_PROJECT_MEMBER_REMOVED_ALIASES = (
    "project_member_removed",
    "project.member_removed",
    "project.member.removed",
    "ProjectMemberRemoved",
    "ProjectMemberRemovedEvent",
)
_COMPANY_MEMBER_ADDED_ALIASES = (
    "company_member_added",
    "company_member_role_updated",
    "company.member_added",
    "company.member.added",
    "company.member_role_updated",
    "company.member.role_updated",
    "CompanyMemberAdded",
    "CompanyMemberAddedEvent",
    "CompanyMemberRoleUpdated",
    "CompanyMemberRoleUpdatedEvent",
)
_COMPANY_MEMBER_REMOVED_ALIASES = (
    "company_member_removed",
    "company.member_removed",
    "company.member.removed",
    "CompanyMemberRemoved",
    "CompanyMemberRemovedEvent",
)
_SUMMARY_ONLY_ALIASES = (
    "ProjectCreated",
    "ProjectCreatedEvent",
    "project.created",
    "project_created",
    "BoardCreated",
    "BoardCreatedEvent",
    "board.created",
    "board_created",
    "InvitationAccepted",
    "InvitationAcceptedEvent",
    "invitation.accepted",
    "invitation_accepted",
    "CompanyCreated",
    "CompanyCreatedEvent",
    "company.created",
    "company_created",
    "CompanyInvitationAccepted",
    "CompanyInvitationAcceptedEvent",
    "company.invitation_accepted",
    "company_invitation_accepted",
    "CommentUpdated",
    "CommentUpdatedEvent",
    "comment.updated",
    "comment_updated",
    "StickerAttachedToTask",
    "StickerAttachedToTaskEvent",
    "sticker.attached",
    "sticker_attached",
    "task.sticker_attached",
    "TimerStarted",
    "TimerStartedEvent",
    "timer.started",
    "timer_started",
    "TimerStopped",
    "TimerStoppedEvent",
    "timer.stopped",
    "timer_stopped",
    "IntervalLogged",
    "IntervalLoggedEvent",
    "interval.logged",
    "interval_logged",
)

EVENT_CALCULATOR_ROUTES: dict[str, tuple[str, ...]] = {
    **{k: ("task_load", "summary") for k in _TASK_CREATED_ALIASES},
    **{k: ("task_load", "summary") for k in _TASK_UPDATED_ALIASES},
    **{k: ("dwell_time", "task_load", "summary") for k in _TASK_MOVED_ALIASES},
    **{k: ("dwell_time", "task_load", "ktu", "summary") for k in _TASK_COMPLETED_ALIASES},
    **{k: ("dwell_time", "task_load", "ktu", "summary") for k in _TASK_REOPENED_ALIASES},
    **{k: ("task_load", "summary") for k in _TASK_DELETED_ALIASES},
    **{k: ("task_load", "summary") for k in _TASK_RESTORED_ALIASES},
    **{k: ("task_load", "summary") for k in _TASK_ASSIGNED_ALIASES},
    **{k: ("task_load", "summary") for k in _PROJECT_MEMBER_ADDED_ALIASES},
    **{k: ("task_load", "summary") for k in _PROJECT_MEMBER_REMOVED_ALIASES},
    **{k: ("task_load", "summary") for k in _COMPANY_MEMBER_ADDED_ALIASES},
    **{k: ("task_load", "summary") for k in _COMPANY_MEMBER_REMOVED_ALIASES},
    **{k: ("summary",) for k in _SUMMARY_ONLY_ALIASES},
    "comment_added": ("ktu", "summary"),
    "CommentAdded": ("ktu", "summary"),
    "CommentAddedEvent": ("ktu", "summary"),
    "comment.added": ("ktu", "summary"),
    "rebuild_requested": ("dwell_time", "task_load", "ktu", "summary"),
}


def _parse_nested_mapping(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            decoded = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        if isinstance(decoded, dict):
            return dict(decoded)
    return {}


def normalize_event_payload(
    payload: dict[str, Any],
    *,
    message_id: str | None = None,
) -> dict[str, Any]:
    """Normalize incoming PHP event payloads (RedisEventPublisher / ActionLogAR)."""
    normalized = dict(payload)

    event_type = (
        normalized.get("event_type") or normalized.get("action_type") or normalized.get("event")
    )
    if isinstance(event_type, str) and event_type.strip():
        normalized["event_type"] = event_type.strip()

    meta: dict[str, Any] = {}
    if "payload" in normalized:
        meta.update(_parse_nested_mapping(normalized.get("payload")))
    if "metadata" in normalized:
        meta.update(_parse_nested_mapping(normalized.get("metadata")))
    normalized["metadata"] = meta

    for key, value in meta.items():
        if key not in normalized or normalized[key] is None:
            normalized[key] = value

    entity_type = normalized.get("entity_type") or normalized.get("entityType")
    if isinstance(entity_type, str) and entity_type.strip().lower() == "task":
        if normalized.get("task_id") is None and normalized.get("taskId") is None:
            raw_eid = normalized.get("entity_id") or normalized.get("entityId")
            if raw_eid is not None:
                normalized["task_id"] = raw_eid

    if message_id and not normalized.get("event_id") and not normalized.get("message_id"):
        normalized["message_id"] = message_id

    return normalized


_TASK_STATE_MARKER_DATE = dt.date(1970, 1, 3)
_MYSQL_RETRYABLE_ERRNOS: frozenset[int] = frozenset({1205, 1213})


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


@asynccontextmanager
async def _engine_advisory_lock(
    db_engine: AsyncEngine,
    namespace: str,
    *key_parts: object,
    timeout_seconds: int = 15,
) -> AsyncIterator[None]:
    raw_key = "|".join(str(part) for part in key_parts)
    digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:44]
    lock_name = f"ep:{namespace}:{digest}"
    async with db_engine.connect() as lock_conn:
        ac_conn = await lock_conn.execution_options(isolation_level="AUTOCOMMIT")
        acquired: Any = (
            await ac_conn.execute(
                text("SELECT GET_LOCK(:name, :timeout)"),
                {"name": lock_name, "timeout": timeout_seconds},
            )
        ).scalar_one()
        if acquired != 1:
            raise TimeoutError(f"Could not acquire MySQL advisory lock: {lock_name}")
        try:
            yield
        finally:
            await ac_conn.execute(
                text("SELECT RELEASE_LOCK(:name)"),
                {"name": lock_name},
            )


class EventProcessingError(RuntimeError):
    pass


class UnroutableEventError(EventProcessingError):
    pass


class HandlerNotRegisteredError(EventProcessingError):
    pass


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

    async def process_event(
        self,
        payload: dict[str, Any],
        *,
        message_id: str | None = None,
    ) -> list[str]:
        if payload.get("__invalid_json__"):
            logger.warning("Skipping invalid JSON event: %s", payload.get("raw"))
            return []

        effective_payload = normalize_event_payload(payload, message_id=message_id)
        event_type = effective_payload.get("event_type")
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
            await handler(effective_payload)
            executed.append(calc_name)

        return executed


def _get_int(payload: dict[str, Any], *keys: str) -> int | None:
    for key in keys:
        value = payload.get(key)
        if value is None or isinstance(value, bool):
            continue
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.strip():
            try:
                return int(value.strip())
            except ValueError as exc:
                raise EventProcessingError(f"Invalid integer field {key}={value!r}") from exc
    return None


def _get_decimal(payload: dict[str, Any], *keys: str, default: Decimal) -> Decimal:
    for key in keys:
        value = payload.get(key)
        if value is None or isinstance(value, bool):
            continue
        try:
            return Decimal(str(value).strip())
        except (InvalidOperation, ValueError) as exc:
            raise EventProcessingError(f"Invalid decimal field {key}={value!r}") from exc
    return default


def _get_event_datetime(payload: dict[str, Any]) -> dt.datetime:
    for key in ("occurred_at", "timestamp", "created_at", "event_time"):
        value = payload.get(key)
        if value is None:
            continue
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
            except ValueError:
                continue
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone(dt.UTC).replace(tzinfo=None)
            return parsed.replace(microsecond=0)
    return dt.datetime.now(dt.UTC).replace(tzinfo=None, microsecond=0)


def _get_date(payload: dict[str, Any], *keys: str) -> dt.date | None:
    for key in keys:
        value = payload.get(key)
        if value is None:
            continue
        if isinstance(value, dt.datetime):
            return value.date()
        if isinstance(value, dt.date):
            return value
        if isinstance(value, str) and value.strip():
            try:
                return dt.date.fromisoformat(value.strip()[:10])
            except ValueError as exc:
                raise EventProcessingError(f"Invalid date field {key}={value!r}") from exc
    return None


def _get_php_api_verify_ssl() -> bool:
    raw = os.getenv("PHP_API_VERIFY_SSL")
    if raw is None:
        return settings.php_api_verify_ssl
    return raw.strip().lower() in {"1", "true", "yes", "on"}


async def _load_task_state_map(session: AsyncSession, task_id: int) -> dict[str, int]:
    stmt = select(AnalyticsSummaryModel).where(
        AnalyticsSummaryModel.scope_type == "system",
        AnalyticsSummaryModel.scope_id == task_id,
        AnalyticsSummaryModel.period_start == _TASK_STATE_MARKER_DATE,
        AnalyticsSummaryModel.period_end == _TASK_STATE_MARKER_DATE,
    )
    rows = list((await session.scalars(stmt)).all())
    return {row.metric_key: int(round(float(row.metric_value))) for row in rows}


async def _resolve_final_columns_for_payload(
    php_client: PHPClient,
    payload: dict[str, Any],
) -> frozenset[int]:
    board_id = _get_int(payload, "board_id", "boardId")
    project_id = _get_int(payload, "project_id", "projectId")
    if board_id is not None:
        columns = await php_client.get_board_columns(board_id)
    elif project_id is not None:
        columns = await php_client.get_project_columns(project_id)
    else:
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
    return frozenset(final_ids)


def build_default_event_processor(
    db_engine: AsyncEngine,
    php_client: PHPClient | None = None,
    redis_client: RedisClient | None = None,
) -> EventProcessor:
    session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    processor = EventProcessor()

    async def handle_dwell_time(payload: dict[str, Any]) -> None:
        event_type = str(payload.get("event_type") or payload.get("event") or "")
        task_id = _get_int(payload, "task_id", "taskId")
        if event_type == "rebuild_requested" and task_id is None:
            return
        if task_id is None:
            raise EventProcessingError("dwell_time handler requires task_id")

        old_column_id = _get_int(
            payload,
            "old_column_id",
            "oldColumnId",
            "from_column_id",
            "fromColumnId",
        )
        new_column_id = _get_int(
            payload,
            "new_column_id",
            "newColumnId",
            "to_column_id",
            "toColumnId",
            "column_id",
            "columnId",
        )
        project_id = _get_int(payload, "project_id", "projectId")
        board_id = _get_int(payload, "board_id", "boardId")
        user_id = _get_int(payload, "user_id", "userId", "assignee_id", "assigneeId")
        event_dt = _get_event_datetime(payload)

        for attempt in range(15):
            try:
                async with session_factory() as session:
                    repo = TaskDwellTimeRepository(session)

                    if old_column_id is not None:
                        await repo.close_interval(
                            task_id=task_id,
                            column_id=old_column_id,
                            left_at=event_dt,
                        )
                    else:
                        open_stmt = (
                            select(TaskDwellTimeModel)
                            .where(
                                TaskDwellTimeModel.task_id == task_id,
                                TaskDwellTimeModel.left_at.is_(None),
                            )
                            .order_by(
                                TaskDwellTimeModel.entered_at.desc(),
                                TaskDwellTimeModel.id.desc(),
                            )
                            .limit(1)
                        )
                        open_row = await session.scalar(open_stmt)
                        # При повторной доставке task.moved новый интервал уже открыт.
                        # Закрывать его как «предыдущий» нельзя: это портит dwell time.
                        if open_row is not None and not (
                            open_row.column_id == new_column_id
                            and open_row.entered_at == event_dt.replace(microsecond=0)
                        ):
                            await repo.close_interval(
                                task_id=task_id,
                                column_id=open_row.column_id,
                                left_at=event_dt,
                                interval_id=open_row.id,
                            )

                    if event_type not in _TASK_COMPLETED_ALIASES and (
                        new_column_id is None or project_id is None or board_id is None
                    ):
                        raise EventProcessingError(
                            "dwell_time handler requires column_id, project_id and board_id"
                        )

                    if (
                        new_column_id is not None
                        and project_id is not None
                        and board_id is not None
                    ):
                        await repo.open_interval(
                            task_id=task_id,
                            column_id=new_column_id,
                            project_id=project_id,
                            board_id=board_id,
                            entered_at=event_dt,
                            user_id=user_id,
                        )

                    await session.commit()
                return
            except OperationalError as exc:
                if _is_retryable_mysql_error(exc) and attempt < 14:
                    await asyncio.sleep(0.015 * (attempt + 1) + random.uniform(0.0, 0.02))
                    continue
                raise

    async def handle_task_load(payload: dict[str, Any]) -> None:
        owned_php_client: PHPClient | None = None
        resolved_php_client = php_client
        if resolved_php_client is None:
            owned_php_client = PHPClient(
                base_url=os.getenv("PHP_API_URL", settings.php_api_url),
                verify_ssl=_get_php_api_verify_ssl(),
            )
            resolved_php_client = owned_php_client

        enriched_payload = dict(payload)
        event_type = str(payload.get("event_type") or payload.get("event") or "")
        task_id = _get_int(payload, "task_id", "taskId")

        if event_type in _TASK_MOVED_ALIASES and php_client is not None:
            has_final_flag = any(
                k in payload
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
            if not has_final_flag:
                final_ids = await _resolve_final_columns_for_payload(php_client, payload)
                if final_ids:
                    old_col = _get_int(
                        payload,
                        "old_column_id",
                        "oldColumnId",
                        "from_column_id",
                        "fromColumnId",
                    )
                    new_col = _get_int(
                        payload,
                        "new_column_id",
                        "newColumnId",
                        "to_column_id",
                        "toColumnId",
                        "column_id",
                        "columnId",
                    )
                    if old_col is not None and "was_final" not in enriched_payload:
                        enriched_payload["was_final"] = old_col in final_ids
                    if new_col is not None:
                        enriched_payload["is_final"] = new_col in final_ids

        lock_user_id = _get_int(
            enriched_payload,
            "assignee_id",
            "assigneeId",
            "new_assignee_id",
            "newAssigneeId",
            "user_id",
            "userId",
        )

        async def _execute_once() -> None:
            async with session_factory() as session:
                state_events = {
                    *_TASK_DELETED_ALIASES,
                    *_TASK_RESTORED_ALIASES,
                    *_TASK_COMPLETED_ALIASES,
                    *_TASK_REOPENED_ALIASES,
                    *_TASK_MOVED_ALIASES,
                    *_TASK_ASSIGNED_ALIASES,
                }
                if task_id is not None and event_type in state_events:
                    state_map = await _load_task_state_map(session, task_id)
                    if state_map:
                        if event_type in {
                            *_TASK_DELETED_ALIASES,
                            *_TASK_RESTORED_ALIASES,
                        } and not any(
                            k in enriched_payload
                            for k in (
                                "is_completed",
                                "isCompleted",
                                "was_completed",
                                "wasCompleted",
                            )
                        ):
                            enriched_payload["is_completed"] = bool(
                                state_map.get("task_state.is_completed", 0)
                            )
                        if (
                            event_type in _TASK_ASSIGNED_ALIASES
                            and not any(
                                k in enriched_payload
                                for k in (
                                    "old_assignee_id",
                                    "oldAssigneeId",
                                    "previous_assignee_id",
                                    "previousAssigneeId",
                                    "old_user_id",
                                    "oldUserId",
                                )
                            )
                            and "task_state.assignee_id" in state_map
                        ):
                            enriched_payload["old_assignee_id"] = state_map[
                                "task_state.assignee_id"
                            ]
                        elif (
                            event_type not in _TASK_ASSIGNED_ALIASES
                            and "assignee_id" not in enriched_payload
                            and "assigneeId" not in enriched_payload
                            and "task_state.assignee_id" in state_map
                        ):
                            enriched_payload["assignee_id"] = state_map["task_state.assignee_id"]
                    await session.rollback()

                calculator = TaskLoadCalculator(
                    repository=UserTaskLoadRepository(session),
                    summary_repository=AnalyticsSummaryRepository(session),
                    php_client=resolved_php_client,
                )
                try:
                    async with session.begin():
                        await calculator.handle_event(enriched_payload)
                except (ValueError, PHPClientError) as exc:
                    raise EventProcessingError(str(exc)) from exc

        try:
            for attempt in range(15):
                try:
                    if lock_user_id is not None and isinstance(db_engine, AsyncEngine):
                        async with _engine_advisory_lock(db_engine, "task_load_user", lock_user_id):
                            await _execute_once()
                    else:
                        await _execute_once()
                    return
                except OperationalError as exc:
                    if _is_retryable_mysql_error(exc) and attempt < 14:
                        await asyncio.sleep(0.015 * (attempt + 1) + random.uniform(0.0, 0.02))
                        continue
                    raise
        finally:
            if owned_php_client is not None:
                await owned_php_client.close()

    async def handle_ktu(payload: dict[str, Any]) -> None:
        event_type = str(payload.get("event_type") or payload.get("event") or "")
        user_id = _get_int(payload, "assignee_id", "assigneeId", "user_id", "userId")
        project_id = _get_int(payload, "project_id", "projectId")
        if event_type == "rebuild_requested" and (user_id is None or project_id is None):
            return
        if user_id is None or project_id is None:
            raise EventProcessingError("ktu handler requires project_id and assignee_id or user_id")

        event_dt = _get_event_datetime(payload)
        event_date = event_dt.date()
        last_day = calendar.monthrange(event_date.year, event_date.month)[1]
        period_start = _get_date(payload, "period_start", "periodStart") or event_date.replace(
            day=1
        )
        period_end = _get_date(payload, "period_end", "periodEnd") or event_date.replace(
            day=last_day
        )

        default_sp = (
            Decimal("1.00")
            if event_type
            in {
                "task_completed",
                "task_reopened",
                *_TASK_COMPLETED_ALIASES,
                *_TASK_REOPENED_ALIASES,
            }
            else Decimal("0")
        )
        sp_delta = _get_decimal(
            payload,
            "story_points",
            "storyPoints",
            "sp",
            default=default_sp,
        )

        for attempt in range(15):
            try:
                async with session_factory() as session:
                    repo = KtuRepository(session)
                    existing_rows = await repo.get_by_project(
                        project_id=project_id,
                        period_start=period_start,
                        period_end=period_end,
                    )
                    user_sp_map: dict[int, Decimal] = {
                        row.user_id: Decimal(row.user_sp_sum)
                        for row in existing_rows
                        if row.period_start == period_start and row.period_end == period_end
                    }

                    current_sp = user_sp_map.get(user_id, Decimal("0.00"))
                    if event_type in _TASK_REOPENED_ALIASES:
                        user_sp_map[user_id] = max(current_sp - sp_delta, Decimal("0.00"))
                    else:
                        user_sp_map[user_id] = current_sp + sp_delta

                    total_sp = sum(user_sp_map.values(), Decimal("0.00"))
                    for uid, u_sp in user_sp_map.items():
                        ktu_value = (
                            ((u_sp / total_sp) * Decimal("100")).quantize(Decimal("0.01"))
                            if total_sp > 0
                            else Decimal("0.00")
                        )
                        await repo.upsert_ktu(
                            user_id=uid,
                            project_id=project_id,
                            period_start=period_start,
                            period_end=period_end,
                            user_sp_sum=u_sp.quantize(Decimal("0.01")),
                            total_sp_sum=total_sp.quantize(Decimal("0.01")),
                            ktu_value=ktu_value,
                            calculated_at=event_dt,
                        )

                    await session.commit()
                return
            except OperationalError as exc:
                if _is_retryable_mysql_error(exc) and attempt < 14:
                    await asyncio.sleep(0.015 * (attempt + 1) + random.uniform(0.0, 0.02))
                    continue
                raise

    async def handle_summary(payload: dict[str, Any]) -> None:
        affected: list[tuple[Any, int, dt.date]] = []
        for attempt in range(15):
            try:
                async with session_factory() as session:
                    calculator = SummaryCalculator(
                        summary_repository=AnalyticsSummaryRepository(session),
                        action_log_repository=ActionLogRepository(session),
                        dwell_time_repository=TaskDwellTimeRepository(session),
                        task_load_repository=UserTaskLoadRepository(session),
                        ktu_repository=KtuRepository(session),
                        php_client=php_client,
                        redis_client=redis_client,
                    )
                    try:
                        affected = await calculator.handle_event(payload, refresh_cache=False)
                    except ValueError as exc:
                        raise EventProcessingError(str(exc)) from exc
                break
            except OperationalError as exc:
                if _is_retryable_mysql_error(exc) and attempt < 14:
                    await asyncio.sleep(0.015 * (attempt + 1) + random.uniform(0.0, 0.02))
                    continue
                raise

        if affected and redis_client is not None:
            unique_scopes: dict[tuple[Any, int], set[dt.date]] = {}
            for scope_type, scope_id, event_date in affected:
                unique_scopes.setdefault((scope_type, scope_id), set()).add(event_date)

            async with session_factory() as read_session:
                reader_calc = SummaryCalculator(
                    summary_repository=AnalyticsSummaryRepository(read_session),
                    action_log_repository=ActionLogRepository(read_session),
                    dwell_time_repository=TaskDwellTimeRepository(read_session),
                    task_load_repository=UserTaskLoadRepository(read_session),
                    ktu_repository=KtuRepository(read_session),
                    php_client=php_client,
                    redis_client=redis_client,
                )
                for (scope_type, scope_id), dates in sorted(unique_scopes.items()):
                    scope_items = [(scope_type, scope_id, d) for d in sorted(dates)]
                    if isinstance(db_engine, AsyncEngine):
                        async with _engine_advisory_lock(
                            db_engine, "summary_cache", scope_type, scope_id
                        ):
                            await reader_calc.refresh_cached_scopes(scope_items)
                    else:
                        await reader_calc.refresh_cached_scopes(scope_items)

    processor.register_calculator("dwell_time", handle_dwell_time)
    processor.register_calculator("task_load", handle_task_load)
    processor.register_calculator("ktu", handle_ktu)
    processor.register_calculator("summary", handle_summary)
    return processor
