import datetime as dt
import hashlib
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, cast

from sqlalchemy import ColumnElement, delete, func, select, text
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.infrastructure.db import (
    ActionLogModel,
    AnalyticsSummaryModel,
    KtuRecordModel,
    TaskDwellTimeModel,
    UserTaskLoadModel,
)
from app.infrastructure.db import engine as default_engine

TimeInterval = Literal["day", "week", "month"]
ScopeType = Literal["system", "company", "project", "board", "user"]

_INTERVAL_FORMATS: dict[TimeInterval, str] = {
    "day": "%Y-%m-%d",
    "week": "%x-W%v",
    "month": "%Y-%m",
}

_VALID_SCOPE_TYPES: frozenset[str] = frozenset(
    {"system", "company", "project", "board", "user"},
)


@dataclass(frozen=True)
class ActionLogPage:
    """Страница выборки событий из журнала действий."""

    items: tuple[ActionLogModel, ...]
    total: int
    page: int
    limit: int


@dataclass(frozen=True)
class ActionTimeBucket:
    """Точка временного ряда количества действий."""

    bucket: str
    count: int


@dataclass(frozen=True)
class ColumnDwellStats:
    """Статистика времени нахождения задач в колонке.

    avg_dwell_seconds и total_dwell_seconds могут быть None, если в колонке
    есть только незавершённые интервалы.
    task_count отражает число уникальных задач (COUNT DISTINCT task_id).
    """

    column_id: int
    avg_dwell_seconds: float | None
    task_count: int
    total_dwell_seconds: int | None = None


@dataclass(frozen=True)
class UserLoadAverage:
    """Средняя нагрузка пользователя по задачам за период.

    days_count отражает количество дневных записей (срезов), попавших в выборку.
    """

    avg_total_tasks: float
    avg_active_tasks: float
    avg_completed_tasks: float
    days_count: int


@dataclass(frozen=True)
class KtuUpsertPayload:
    """Данные одной записи КТУ для пакетного сохранения за период проекта."""

    user_id: int
    user_sp_sum: Decimal
    total_sp_sum: Decimal
    ktu_value: Decimal
    calculated_at: dt.datetime


def _to_start_datetime(value: dt.datetime | dt.date) -> dt.datetime:
    """Приводит начало периода к datetime (00:00:00 для date)."""
    if isinstance(value, dt.datetime):
        return value.replace(microsecond=0)
    return dt.datetime.combine(value, dt.time.min)


def _to_end_datetime(value: dt.datetime | dt.date) -> tuple[dt.datetime, bool]:
    """Приводит конец периода к datetime (секундная точность) и флаг строгого <."""
    if isinstance(value, dt.datetime):
        return value.replace(microsecond=0), False
    next_day = dt.datetime.combine(value + dt.timedelta(days=1), dt.time.min)
    return next_day, True


def _validate_period(
    period_start: dt.datetime | dt.date | None,
    period_end: dt.datetime | dt.date | None,
) -> None:
    """Проверяет корректность границ периода (period_start <= period_end)."""
    if period_start is None or period_end is None:
        return
    start_dt = _to_start_datetime(period_start)
    end_dt = (
        period_end.replace(microsecond=0)
        if isinstance(period_end, dt.datetime)
        else dt.datetime.combine(period_end, dt.time.max.replace(microsecond=0))
    )
    if start_dt > end_dt:
        raise ValueError("period_start must be <= period_end")


def _eq_or_is_null(column: Any, value: Any) -> ColumnElement[bool]:
    """Возвращает условие равенства или IS NULL для опционального значения."""
    if value is None:
        return cast(ColumnElement[bool], column.is_(None))
    return cast(ColumnElement[bool], column == value)


@asynccontextmanager
async def _mysql_advisory_lock(
    session: AsyncSession,
    namespace: str,
    *key_parts: object,
    timeout_seconds: int = 10,
) -> AsyncIterator[None]:
    """Берёт именованную блокировку MySQL GET_LOCK на отдельном соединении.

    Отдельное AUTOCOMMIT-соединение гарантирует, что commit() на session
    не вернёт соединение с удерживаемым локом обратно в пул до RELEASE_LOCK.
    """
    raw_key = "|".join(str(part) for part in key_parts)
    digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:44]
    lock_name = f"py06:{namespace}:{digest}"
    bind = session.bind
    lock_engine = bind if isinstance(bind, AsyncEngine) else default_engine

    async with lock_engine.connect() as lock_conn:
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


class ActionLogRepository:
    """Репозиторий для записи, фильтрации и агрегации событий в MySQL 8.0."""

    def __init__(self, session: AsyncSession) -> None:
        """Инициализирует репозиторий асинхронной сессией БД."""
        self._session = session

    async def record_action(
        self,
        *,
        user_id: int,
        action_type: str,
        entity_type: str,
        entity_id: int,
        created_at: dt.datetime,
        project_id: int | None = None,
        board_id: int | None = None,
        company_id: int | None = None,
        payload: dict[str, Any] | None = None,
    ) -> ActionLogModel:
        """Идемпотентно сохраняет событие в action_log с защитой от гонок."""
        normalized_created = created_at.replace(microsecond=0)
        async with _mysql_advisory_lock(
            self._session,
            "action",
            user_id,
            action_type,
            entity_type,
            entity_id,
            project_id,
            board_id,
            company_id,
            normalized_created.isoformat(),
        ):
            existing_stmt = (
                select(ActionLogModel)
                .where(
                    ActionLogModel.user_id == user_id,
                    ActionLogModel.action_type == action_type,
                    ActionLogModel.entity_type == entity_type,
                    ActionLogModel.entity_id == entity_id,
                    _eq_or_is_null(ActionLogModel.project_id, project_id),
                    _eq_or_is_null(ActionLogModel.board_id, board_id),
                    _eq_or_is_null(ActionLogModel.company_id, company_id),
                    ActionLogModel.created_at == normalized_created,
                )
                .limit(1)
                .with_for_update()
            )
            existing = await self._session.scalar(existing_stmt)
            if existing is not None:
                await self._session.commit()
                return existing

            record = ActionLogModel(
                user_id=user_id,
                action_type=action_type,
                entity_type=entity_type,
                entity_id=entity_id,
                project_id=project_id,
                board_id=board_id,
                company_id=company_id,
                metadata_=payload,
                created_at=normalized_created,
            )
            self._session.add(record)
            await self._session.commit()
            return record

    async def list_actions(
        self,
        *,
        user_id: int | None = None,
        project_id: int | None = None,
        board_id: int | None = None,
        company_id: int | None = None,
        action_type: str | None = None,
        period_start: dt.datetime | dt.date | None = None,
        period_end: dt.datetime | dt.date | None = None,
        page: int = 1,
        limit: int = 50,
    ) -> ActionLogPage:
        """Возвращает страницу событий с фильтрацией по разрезу и периоду."""
        if page < 1:
            raise ValueError("page must be >= 1")
        if limit < 1 or limit > 100:
            raise ValueError("limit must be between 1 and 100")

        filters = self._build_filters(
            user_id=user_id,
            project_id=project_id,
            board_id=board_id,
            company_id=company_id,
            action_type=action_type,
            period_start=period_start,
            period_end=period_end,
        )
        count_stmt = select(func.count(ActionLogModel.id)).where(*filters)
        total = int((await self._session.scalar(count_stmt)) or 0)

        offset = (page - 1) * limit
        items_stmt = (
            select(ActionLogModel)
            .where(*filters)
            .order_by(ActionLogModel.created_at.desc(), ActionLogModel.id.desc())
            .offset(offset)
            .limit(limit)
        )
        items = tuple((await self._session.scalars(items_stmt)).all())
        return ActionLogPage(items=items, total=total, page=page, limit=limit)

    async def count_by_action_type(
        self,
        *,
        user_id: int | None = None,
        project_id: int | None = None,
        board_id: int | None = None,
        company_id: int | None = None,
        period_start: dt.datetime | dt.date | None = None,
        period_end: dt.datetime | dt.date | None = None,
    ) -> dict[str, int]:
        """Агрегирует количество действий по каждому action_type."""
        filters = self._build_filters(
            user_id=user_id,
            project_id=project_id,
            board_id=board_id,
            company_id=company_id,
            period_start=period_start,
            period_end=period_end,
        )
        stmt = (
            select(ActionLogModel.action_type, func.count(ActionLogModel.id))
            .where(*filters)
            .group_by(ActionLogModel.action_type)
            .order_by(ActionLogModel.action_type.asc())
        )
        rows = (await self._session.execute(stmt)).all()
        return {str(action_name): int(count) for action_name, count in rows}

    async def aggregate_by_interval(
        self,
        *,
        interval: TimeInterval = "day",
        user_id: int | None = None,
        project_id: int | None = None,
        board_id: int | None = None,
        company_id: int | None = None,
        action_type: str | None = None,
        period_start: dt.datetime | dt.date | None = None,
        period_end: dt.datetime | dt.date | None = None,
    ) -> list[ActionTimeBucket]:
        """Агрегирует количество действий по временным интервалам (day/week/month)."""
        date_format = _INTERVAL_FORMATS.get(interval)
        if date_format is None:
            raise ValueError(f"Unsupported interval: {interval}")

        filters = self._build_filters(
            user_id=user_id,
            project_id=project_id,
            board_id=board_id,
            company_id=company_id,
            action_type=action_type,
            period_start=period_start,
            period_end=period_end,
        )
        bucket_expr = func.date_format(ActionLogModel.created_at, date_format)
        stmt = (
            select(bucket_expr, func.count(ActionLogModel.id))
            .where(*filters)
            .group_by(bucket_expr)
            .order_by(bucket_expr.asc())
        )
        rows: Sequence[Any] = (await self._session.execute(stmt)).all()
        return [ActionTimeBucket(bucket=str(bucket), count=int(count)) for bucket, count in rows]

    @staticmethod
    def _build_filters(
        *,
        user_id: int | None = None,
        project_id: int | None = None,
        board_id: int | None = None,
        company_id: int | None = None,
        action_type: str | None = None,
        period_start: dt.datetime | dt.date | None = None,
        period_end: dt.datetime | dt.date | None = None,
    ) -> list[ColumnElement[bool]]:
        """Формирует список SQL-фильтров по разрезам и периоду."""
        _validate_period(period_start, period_end)
        filters: list[ColumnElement[bool]] = []
        if user_id is not None:
            filters.append(ActionLogModel.user_id == user_id)
        if project_id is not None:
            filters.append(ActionLogModel.project_id == project_id)
        if board_id is not None:
            filters.append(ActionLogModel.board_id == board_id)
        if company_id is not None:
            filters.append(ActionLogModel.company_id == company_id)
        if action_type is not None:
            filters.append(ActionLogModel.action_type == action_type)
        if period_start is not None:
            filters.append(ActionLogModel.created_at >= _to_start_datetime(period_start))
        if period_end is not None:
            end_dt, is_strict = _to_end_datetime(period_end)
            if is_strict:
                filters.append(ActionLogModel.created_at < end_dt)
            else:
                filters.append(ActionLogModel.created_at <= end_dt)
        return filters


class TaskDwellTimeRepository:
    """Репозиторий интервалов нахождения задач в колонках канбан-доски."""

    def __init__(self, session: AsyncSession, *, auto_commit: bool = True) -> None:
        """Инициализирует репозиторий асинхронной сессией БД."""
        self._session = session
        self._auto_commit = auto_commit

    async def open_interval(
        self,
        *,
        task_id: int,
        column_id: int,
        project_id: int,
        board_id: int,
        entered_at: dt.datetime,
        user_id: int | None = None,
        commit: bool | None = None,
    ) -> TaskDwellTimeModel:
        """Идемпотентно открывает интервал задачи в колонке с защитой от гонок."""
        should_commit = self._auto_commit if commit is None else commit
        normalized_entered = entered_at.replace(microsecond=0)
        async with _mysql_advisory_lock(self._session, "dwell", task_id, column_id):
            existing_stmt = (
                select(TaskDwellTimeModel)
                .where(
                    TaskDwellTimeModel.task_id == task_id,
                    TaskDwellTimeModel.column_id == column_id,
                    TaskDwellTimeModel.entered_at == normalized_entered,
                )
                .limit(1)
                .with_for_update()
            )
            existing = await self._session.scalar(existing_stmt)
            if existing is not None:
                if should_commit:
                    await self._session.commit()
                return existing

            open_stmt = (
                select(TaskDwellTimeModel)
                .where(
                    TaskDwellTimeModel.task_id == task_id,
                    TaskDwellTimeModel.column_id == column_id,
                    TaskDwellTimeModel.left_at.is_(None),
                    TaskDwellTimeModel.entered_at <= normalized_entered,
                )
                .order_by(TaskDwellTimeModel.entered_at.desc(), TaskDwellTimeModel.id.desc())
                .limit(1)
                .with_for_update()
            )
            already_open = await self._session.scalar(open_stmt)
            if already_open is not None:
                if should_commit:
                    await self._session.commit()
                return already_open

            record = TaskDwellTimeModel(
                task_id=task_id,
                column_id=column_id,
                project_id=project_id,
                board_id=board_id,
                entered_at=normalized_entered,
                left_at=None,
                dwell_seconds=None,
                user_id=user_id,
            )
            self._session.add(record)
            if should_commit:
                await self._session.commit()
            else:
                await self._session.flush()
            return record

    async def close_interval(
        self,
        *,
        task_id: int,
        column_id: int,
        left_at: dt.datetime,
        entered_at: dt.datetime | None = None,
        interval_id: int | None = None,
        commit: bool | None = None,
    ) -> TaskDwellTimeModel | None:
        """Идемпотентно закрывает открытый интервал и рассчитывает dwell_seconds."""
        should_commit = self._auto_commit if commit is None else commit
        normalized_left = left_at.replace(microsecond=0)
        if entered_at is not None:
            _validate_period(entered_at, normalized_left)

        base_filters: list[ColumnElement[bool]] = [
            TaskDwellTimeModel.task_id == task_id,
            TaskDwellTimeModel.column_id == column_id,
        ]
        if interval_id is not None:
            base_filters.append(TaskDwellTimeModel.id == interval_id)
        if entered_at is not None:
            base_filters.append(
                TaskDwellTimeModel.entered_at == entered_at.replace(microsecond=0),
            )

        async with _mysql_advisory_lock(self._session, "dwell", task_id, column_id):
            already_closed_stmt = (
                select(TaskDwellTimeModel)
                .where(*base_filters, TaskDwellTimeModel.left_at == normalized_left)
                .order_by(TaskDwellTimeModel.id.desc())
                .limit(1)
                .with_for_update()
            )
            closed_record = await self._session.scalar(already_closed_stmt)
            if closed_record is not None:
                if should_commit:
                    await self._session.commit()
                return closed_record

            open_stmt = (
                select(TaskDwellTimeModel)
                .where(
                    *base_filters,
                    TaskDwellTimeModel.left_at.is_(None),
                    TaskDwellTimeModel.entered_at <= normalized_left,
                )
                .order_by(TaskDwellTimeModel.entered_at.desc(), TaskDwellTimeModel.id.desc())
                .limit(1)
                .with_for_update()
            )
            record = await self._session.scalar(open_stmt)
            if record is None:
                return None

            record.left_at = normalized_left
            record.dwell_seconds = int((normalized_left - record.entered_at).total_seconds())
            if should_commit:
                await self._session.commit()
            else:
                await self._session.flush()
            return record

    async def get_open_interval(
        self,
        *,
        task_id: int,
        column_id: int,
    ) -> TaskDwellTimeModel | None:
        """Возвращает текущий открытый интервал задачи в указанной колонке (или None)."""
        stmt = (
            select(TaskDwellTimeModel)
            .where(
                TaskDwellTimeModel.task_id == task_id,
                TaskDwellTimeModel.column_id == column_id,
                TaskDwellTimeModel.left_at.is_(None),
            )
            .order_by(TaskDwellTimeModel.entered_at.desc(), TaskDwellTimeModel.id.desc())
            .limit(1)
        )
        return await self._session.scalar(stmt)

    async def get_average_by_column(
        self,
        *,
        task_id: int | None = None,
        project_id: int | None = None,
        board_id: int | None = None,
        period_start: dt.datetime | dt.date | None = None,
        period_end: dt.datetime | dt.date | None = None,
    ) -> list[ColumnDwellStats]:
        """Возвращает статистику по колонкам для задачи, проекта, доски или системы."""
        _validate_period(period_start, period_end)
        filters: list[ColumnElement[bool]] = []
        if task_id is not None:
            filters.append(TaskDwellTimeModel.task_id == task_id)
        if project_id is not None:
            filters.append(TaskDwellTimeModel.project_id == project_id)
        if board_id is not None:
            filters.append(TaskDwellTimeModel.board_id == board_id)
        if period_start is not None:
            filters.append(TaskDwellTimeModel.entered_at >= _to_start_datetime(period_start))
        if period_end is not None:
            end_dt, is_strict = _to_end_datetime(period_end)
            if is_strict:
                filters.append(TaskDwellTimeModel.entered_at < end_dt)
            else:
                filters.append(TaskDwellTimeModel.entered_at <= end_dt)

        stmt = (
            select(
                TaskDwellTimeModel.column_id,
                func.avg(TaskDwellTimeModel.dwell_seconds),
                func.count(func.distinct(TaskDwellTimeModel.task_id)),
                func.sum(TaskDwellTimeModel.dwell_seconds),
            )
            .where(*filters)
            .group_by(TaskDwellTimeModel.column_id)
            .order_by(TaskDwellTimeModel.column_id.asc())
        )
        rows: Sequence[Any] = (await self._session.execute(stmt)).all()
        return [
            ColumnDwellStats(
                column_id=int(column_id),
                avg_dwell_seconds=float(avg_seconds) if avg_seconds is not None else None,
                task_count=int(task_count),
                total_dwell_seconds=int(total_seconds) if total_seconds is not None else None,
            )
            for column_id, avg_seconds, task_count, total_seconds in rows
        ]


class UserTaskLoadRepository:
    """Репозиторий дневных срезов нагрузки пользователей по задачам."""

    def __init__(self, session: AsyncSession) -> None:
        """Инициализирует репозиторий асинхронной сессией БД."""
        self._session = session

    async def upsert_daily_load(
        self,
        *,
        user_id: int,
        project_id: int | None,
        date: dt.date,
        total_tasks: int,
        active_tasks: int,
        completed_tasks: int,
        commit: bool = True,
    ) -> UserTaskLoadModel:
        """Идемпотентно создаёт или обновляет дневной срез нагрузки пользователя.

        Для project_id != None используется атомарный MySQL ON DUPLICATE KEY UPDATE.
        Для project_id=None (агрегат по всем проектам) используется GET_LOCK + FOR UPDATE.
        """
        if project_id is None:
            async with _mysql_advisory_lock(self._session, "task_load", user_id, date.isoformat()):
                existing_stmt = (
                    select(UserTaskLoadModel)
                    .where(
                        UserTaskLoadModel.user_id == user_id,
                        UserTaskLoadModel.project_id.is_(None),
                        UserTaskLoadModel.date == date,
                    )
                    .limit(1)
                    .with_for_update()
                )
                existing = await self._session.scalar(existing_stmt)
                if existing is not None:
                    existing.total_tasks = total_tasks
                    existing.active_tasks = active_tasks
                    existing.completed_tasks = completed_tasks
                    if commit:
                        await self._session.commit()
                    else:
                        await self._session.flush()
                    return existing

                record = UserTaskLoadModel(
                    user_id=user_id,
                    project_id=None,
                    date=date,
                    total_tasks=total_tasks,
                    active_tasks=active_tasks,
                    completed_tasks=completed_tasks,
                )
                self._session.add(record)
                if commit:
                    await self._session.commit()
                else:
                    await self._session.flush()
                return record

        insert_stmt = mysql_insert(UserTaskLoadModel).values(
            user_id=user_id,
            project_id=project_id,
            date=date,
            total_tasks=total_tasks,
            active_tasks=active_tasks,
            completed_tasks=completed_tasks,
        )
        upsert_stmt = insert_stmt.on_duplicate_key_update(
            total_tasks=insert_stmt.inserted.total_tasks,
            active_tasks=insert_stmt.inserted.active_tasks,
            completed_tasks=insert_stmt.inserted.completed_tasks,
        )
        await self._session.execute(upsert_stmt)

        saved_stmt = (
            select(UserTaskLoadModel)
            .where(
                UserTaskLoadModel.user_id == user_id,
                UserTaskLoadModel.project_id == project_id,
                UserTaskLoadModel.date == date,
            )
            .execution_options(populate_existing=True)
        )
        saved = await self._session.scalar(saved_stmt)
        if saved is None:
            raise RuntimeError("Upserted UserTaskLoadModel row was not found")
        return saved

    async def get_dynamics(
        self,
        *,
        user_id: int,
        project_id: int | None = None,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
    ) -> list[UserTaskLoadModel]:
        """Возвращает динамику нагрузки пользователя по дням (None = общий срез)."""
        filters = self._build_filters(
            user_id=user_id,
            project_id=project_id,
            period_start=period_start,
            period_end=period_end,
        )
        stmt = select(UserTaskLoadModel).where(*filters).order_by(UserTaskLoadModel.date.asc())
        return list((await self._session.scalars(stmt)).all())

    async def get_average_load(
        self,
        *,
        user_id: int,
        project_id: int | None = None,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
    ) -> UserLoadAverage:
        """Рассчитывает среднюю нагрузку пользователя (None = общий срез)."""
        filters = self._build_filters(
            user_id=user_id,
            project_id=project_id,
            period_start=period_start,
            period_end=period_end,
        )
        stmt = select(
            func.avg(UserTaskLoadModel.total_tasks),
            func.avg(UserTaskLoadModel.active_tasks),
            func.avg(UserTaskLoadModel.completed_tasks),
            func.count(UserTaskLoadModel.id),
        ).where(*filters)
        row: Any = (await self._session.execute(stmt)).one()
        avg_total, avg_active, avg_completed, days_count = row
        return UserLoadAverage(
            avg_total_tasks=float(avg_total) if avg_total is not None else 0.0,
            avg_active_tasks=float(avg_active) if avg_active is not None else 0.0,
            avg_completed_tasks=float(avg_completed) if avg_completed is not None else 0.0,
            days_count=int(days_count or 0),
        )

    @staticmethod
    def _build_filters(
        *,
        user_id: int,
        project_id: int | None = None,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
    ) -> list[ColumnElement[bool]]:
        """Формирует SQL-фильтры по пользователю, проекту и датам."""
        _validate_period(period_start, period_end)
        filters: list[ColumnElement[bool]] = [
            UserTaskLoadModel.user_id == user_id,
            _eq_or_is_null(UserTaskLoadModel.project_id, project_id),
        ]
        if period_start is not None:
            filters.append(UserTaskLoadModel.date >= period_start)
        if period_end is not None:
            filters.append(UserTaskLoadModel.date <= period_end)
        return filters


class KtuRepository:
    """Репозиторий записей расчёта КТУ участников по проектам."""

    def __init__(self, session: AsyncSession) -> None:
        """Инициализирует репозиторий асинхронной сессией БД."""
        self._session = session

    async def upsert_ktu(
        self,
        *,
        user_id: int,
        project_id: int,
        period_start: dt.date,
        period_end: dt.date,
        user_sp_sum: Decimal,
        total_sp_sum: Decimal,
        ktu_value: Decimal,
        calculated_at: dt.datetime,
    ) -> KtuRecordModel:
        """Атомарно создаёт или обновляет запись КТУ для участника и периода."""
        _validate_period(period_start, period_end)
        normalized_calc = calculated_at.replace(microsecond=0)
        insert_stmt = mysql_insert(KtuRecordModel).values(
            user_id=user_id,
            project_id=project_id,
            period_start=period_start,
            period_end=period_end,
            user_sp_sum=user_sp_sum,
            total_sp_sum=total_sp_sum,
            ktu_value=ktu_value,
            calculated_at=normalized_calc,
        )
        upsert_stmt = insert_stmt.on_duplicate_key_update(
            user_sp_sum=insert_stmt.inserted.user_sp_sum,
            total_sp_sum=insert_stmt.inserted.total_sp_sum,
            ktu_value=insert_stmt.inserted.ktu_value,
            calculated_at=insert_stmt.inserted.calculated_at,
        )
        await self._session.execute(upsert_stmt)

        saved_stmt = (
            select(KtuRecordModel)
            .where(
                KtuRecordModel.user_id == user_id,
                KtuRecordModel.project_id == project_id,
                KtuRecordModel.period_start == period_start,
                KtuRecordModel.period_end == period_end,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        saved = await self._session.scalar(saved_stmt)
        if saved is None:
            raise RuntimeError("Upserted KtuRecordModel row was not found")
        return saved

    async def get_by_project(
        self,
        *,
        project_id: int,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
    ) -> list[KtuRecordModel]:
        """Возвращает записи КТУ проекта, пересекающиеся с указанным периодом."""
        _validate_period(period_start, period_end)
        filters: list[ColumnElement[bool]] = [KtuRecordModel.project_id == project_id]
        if period_start is not None:
            filters.append(KtuRecordModel.period_end >= period_start)
        if period_end is not None:
            filters.append(KtuRecordModel.period_start <= period_end)

        stmt = (
            select(KtuRecordModel)
            .where(*filters)
            .order_by(KtuRecordModel.ktu_value.desc(), KtuRecordModel.user_id.asc())
        )
        return list((await self._session.scalars(stmt)).all())

    async def get_by_user(
        self,
        *,
        user_id: int,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
    ) -> list[KtuRecordModel]:
        """Возвращает записи КТУ пользователя по проектам за пересекающийся период."""
        _validate_period(period_start, period_end)
        filters: list[ColumnElement[bool]] = [KtuRecordModel.user_id == user_id]
        if period_start is not None:
            filters.append(KtuRecordModel.period_end >= period_start)
        if period_end is not None:
            filters.append(KtuRecordModel.period_start <= period_end)

        stmt = (
            select(KtuRecordModel)
            .where(*filters)
            .order_by(KtuRecordModel.period_start.desc(), KtuRecordModel.project_id.asc())
        )
        return list((await self._session.scalars(stmt)).all())

    async def delete_by_project_period(
        self,
        *,
        project_id: int,
        period_start: dt.date,
        period_end: dt.date,
        exclude_user_ids: Sequence[int] | None = None,
    ) -> int:
        """Удаляет устаревшие записи КТУ проекта за точный период."""
        _validate_period(period_start, period_end)
        filters: list[ColumnElement[bool]] = [
            KtuRecordModel.project_id == project_id,
            KtuRecordModel.period_start == period_start,
            KtuRecordModel.period_end == period_end,
        ]
        if exclude_user_ids:
            filters.append(KtuRecordModel.user_id.notin_(exclude_user_ids))
        result = await self._session.execute(delete(KtuRecordModel).where(*filters))
        return int(getattr(result, "rowcount", 0) or 0)

    async def replace_project_period(
        self,
        *,
        project_id: int,
        period_start: dt.date,
        period_end: dt.date,
        records: Sequence[KtuUpsertPayload],
        commit: bool = True,
    ) -> list[KtuRecordModel]:
        """Атомарно заменяет записи КТУ проекта за период под MySQL advisory-блокировкой."""
        _validate_period(period_start, period_end)
        async with _mysql_advisory_lock(
            self._session,
            "ktu",
            project_id,
            period_start.isoformat(),
            period_end.isoformat(),
        ):
            if not records:
                await self.delete_by_project_period(
                    project_id=project_id,
                    period_start=period_start,
                    period_end=period_end,
                )
                if commit:
                    await self._session.commit()
                else:
                    await self._session.flush()
                return []

            saved: list[KtuRecordModel] = []
            for item in sorted(records, key=lambda rec: rec.user_id):
                row = await self.upsert_ktu(
                    user_id=item.user_id,
                    project_id=project_id,
                    period_start=period_start,
                    period_end=period_end,
                    user_sp_sum=item.user_sp_sum,
                    total_sp_sum=item.total_sp_sum,
                    ktu_value=item.ktu_value,
                    calculated_at=item.calculated_at,
                )
                saved.append(row)

            await self.delete_by_project_period(
                project_id=project_id,
                period_start=period_start,
                period_end=period_end,
                exclude_user_ids=[item.user_id for item in records],
            )
            if commit:
                await self._session.commit()
            else:
                await self._session.flush()
            return saved

    async def commit(self) -> None:
        """Фиксирует текущую транзакцию сессии БД."""
        await self._session.commit()


class AnalyticsSummaryRepository:
    """Репозиторий предвычисленных сводных метрик по 5 разрезам."""

    def __init__(self, session: AsyncSession) -> None:
        """Инициализирует репозиторий асинхронной сессией БД."""
        self._session = session

    async def upsert_summary(
        self,
        *,
        scope_type: ScopeType,
        scope_id: int,
        metric_key: str,
        metric_value: Decimal,
        period_start: dt.date | None,
        period_end: dt.date | None,
        calculated_at: dt.datetime,
        commit: bool = True,
    ) -> AnalyticsSummaryModel:
        """Идемпотентно создаёт или обновляет сводную метрику.

        Периоды (None, None) используются для all-time метрик (защищены GET_LOCK).
        """
        if scope_type not in _VALID_SCOPE_TYPES:
            raise ValueError(f"Unsupported scope_type: {scope_type}")
        _validate_period(period_start, period_end)
        normalized_calc = calculated_at.replace(microsecond=0)

        if period_start is None or period_end is None:
            async with _mysql_advisory_lock(
                self._session,
                "summary",
                scope_type,
                scope_id,
                metric_key,
                period_start.isoformat() if period_start else "none",
                period_end.isoformat() if period_end else "none",
            ):
                existing_stmt = (
                    select(AnalyticsSummaryModel)
                    .where(
                        AnalyticsSummaryModel.scope_type == scope_type,
                        AnalyticsSummaryModel.scope_id == scope_id,
                        AnalyticsSummaryModel.metric_key == metric_key,
                        _eq_or_is_null(AnalyticsSummaryModel.period_start, period_start),
                        _eq_or_is_null(AnalyticsSummaryModel.period_end, period_end),
                    )
                    .limit(1)
                    .with_for_update()
                )
                existing = await self._session.scalar(existing_stmt)
                if existing is not None:
                    existing.metric_value = metric_value
                    existing.calculated_at = normalized_calc
                    if commit:
                        await self._session.commit()
                    else:
                        await self._session.flush()
                    return existing

                record = AnalyticsSummaryModel(
                    scope_type=scope_type,
                    scope_id=scope_id,
                    metric_key=metric_key,
                    metric_value=metric_value,
                    period_start=period_start,
                    period_end=period_end,
                    calculated_at=normalized_calc,
                )
                self._session.add(record)
                if commit:
                    await self._session.commit()
                else:
                    await self._session.flush()
                return record

        insert_stmt = mysql_insert(AnalyticsSummaryModel).values(
            scope_type=scope_type,
            scope_id=scope_id,
            metric_key=metric_key,
            metric_value=metric_value,
            period_start=period_start,
            period_end=period_end,
            calculated_at=normalized_calc,
        )
        upsert_stmt = insert_stmt.on_duplicate_key_update(
            metric_value=insert_stmt.inserted.metric_value,
            calculated_at=insert_stmt.inserted.calculated_at,
        )
        await self._session.execute(upsert_stmt)

        saved_stmt = (
            select(AnalyticsSummaryModel)
            .where(
                AnalyticsSummaryModel.scope_type == scope_type,
                AnalyticsSummaryModel.scope_id == scope_id,
                AnalyticsSummaryModel.metric_key == metric_key,
                AnalyticsSummaryModel.period_start == period_start,
                AnalyticsSummaryModel.period_end == period_end,
            )
            # При REPEATABLE READ обычный SELECT может не увидеть строку,
            # созданную другим воркером после снимка текущей транзакции.
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        saved = await self._session.scalar(saved_stmt)
        if saved is None:
            raise RuntimeError("Upserted AnalyticsSummaryModel row was not found")
        return saved

    async def get_summary(
        self,
        *,
        scope_type: ScopeType,
        scope_id: int,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
        metric_key: str | None = None,
    ) -> list[AnalyticsSummaryModel]:
        """Читает сводные метрики по разрезу, ID и периоду (None = all-time)."""
        if scope_type not in _VALID_SCOPE_TYPES:
            raise ValueError(f"Unsupported scope_type: {scope_type}")
        _validate_period(period_start, period_end)

        filters: list[ColumnElement[bool]] = [
            AnalyticsSummaryModel.scope_type == scope_type,
            AnalyticsSummaryModel.scope_id == scope_id,
            _eq_or_is_null(AnalyticsSummaryModel.period_start, period_start),
            _eq_or_is_null(AnalyticsSummaryModel.period_end, period_end),
        ]
        if metric_key is not None:
            filters.append(AnalyticsSummaryModel.metric_key == metric_key)

        stmt = (
            select(AnalyticsSummaryModel)
            .where(*filters)
            .order_by(AnalyticsSummaryModel.metric_key.asc())
        )
        return list((await self._session.scalars(stmt)).all())
