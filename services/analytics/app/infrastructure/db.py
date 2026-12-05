import datetime as dt
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

from sqlalchemy import Date, DateTime, Index, Numeric, String, UniqueConstraint
from sqlalchemy.dialects.mysql import BIGINT, INTEGER, JSON
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.config import settings


class Base(DeclarativeBase):
    """Базовый класс для всех ORM-моделей сервиса аналитики."""


engine: AsyncEngine = create_async_engine(
    settings.mysql_dsn,
    pool_pre_ping=True,
    pool_recycle=1800,
    pool_size=5,
    max_overflow=10,
)

async_session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def get_db_session() -> AsyncIterator[AsyncSession]:
    """Возвращает асинхронную сессию БД для работы с MySQL."""
    async with async_session_factory() as session:
        yield session


class ActionLogModel(Base):
    """ORM-модель таблицы сырых событий действий пользователей."""

    __tablename__ = "analytics_action_log"
    __table_args__ = (
        Index("idx_action_log_user_created", "user_id", "created_at"),
        Index("idx_action_log_project_created", "project_id", "created_at"),
        Index("idx_action_log_company_created", "company_id", "created_at"),
        Index("idx_action_log_action_type", "action_type"),
    )

    id: Mapped[int] = mapped_column(BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BIGINT(), nullable=False)
    action_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_id: Mapped[int] = mapped_column(INTEGER(unsigned=True), nullable=False)
    project_id: Mapped[int | None] = mapped_column(INTEGER(unsigned=True), nullable=True)
    board_id: Mapped[int | None] = mapped_column(INTEGER(unsigned=True), nullable=True)
    company_id: Mapped[int | None] = mapped_column(INTEGER(unsigned=True), nullable=True)
    metadata_: Mapped[dict[str, Any] | None] = mapped_column("metadata", JSON(), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(), nullable=False)


class TaskDwellTimeModel(Base):
    """ORM-модель таблицы времени нахождения задач в колонках."""

    __tablename__ = "analytics_task_dwell_time"
    __table_args__ = (
        Index("idx_dwell_task", "task_id"),
        Index("idx_dwell_column_entered", "column_id", "entered_at"),
    )

    id: Mapped[int] = mapped_column(BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(INTEGER(unsigned=True), nullable=False)
    column_id: Mapped[int] = mapped_column(INTEGER(unsigned=True), nullable=False)
    project_id: Mapped[int] = mapped_column(INTEGER(unsigned=True), nullable=False)
    board_id: Mapped[int] = mapped_column(INTEGER(unsigned=True), nullable=False)
    entered_at: Mapped[dt.datetime] = mapped_column(DateTime(), nullable=False)
    left_at: Mapped[dt.datetime | None] = mapped_column(DateTime(), nullable=True)
    dwell_seconds: Mapped[int | None] = mapped_column(INTEGER(unsigned=True), nullable=True)
    user_id: Mapped[int | None] = mapped_column(BIGINT(), nullable=True)


class UserTaskLoadModel(Base):
    """ORM-модель таблицы дневных срезов нагрузки пользователей по задачам."""

    __tablename__ = "analytics_user_task_load"
    __table_args__ = (
        UniqueConstraint("user_id", "project_id", "date", name="unique_user_project_date"),
        Index("idx_task_load_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BIGINT(), nullable=False)
    project_id: Mapped[int | None] = mapped_column(INTEGER(unsigned=True), nullable=True)
    date: Mapped[dt.date] = mapped_column(Date(), nullable=False)
    total_tasks: Mapped[int] = mapped_column(INTEGER(unsigned=True), nullable=False)
    active_tasks: Mapped[int] = mapped_column(INTEGER(unsigned=True), nullable=False)
    completed_tasks: Mapped[int] = mapped_column(INTEGER(unsigned=True), nullable=False)


class KtuRecordModel(Base):
    """ORM-модель таблицы расчётов КТУ пользователей по проектам."""

    __tablename__ = "analytics_ktu_records"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "project_id",
            "period_start",
            "period_end",
            name="unique_ktu_period",
        ),
        Index("idx_ktu_project_period", "project_id", "period_start"),
    )

    id: Mapped[int] = mapped_column(BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BIGINT(), nullable=False)
    project_id: Mapped[int] = mapped_column(INTEGER(unsigned=True), nullable=False)
    period_start: Mapped[dt.date] = mapped_column(Date(), nullable=False)
    period_end: Mapped[dt.date] = mapped_column(Date(), nullable=False)
    user_sp_sum: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    total_sp_sum: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    ktu_value: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    calculated_at: Mapped[dt.datetime] = mapped_column(DateTime(), nullable=False)


class AnalyticsSummaryModel(Base):
    """ORM-модель таблицы предвычисленных сводных метрик по 5 разрезам."""

    __tablename__ = "analytics_summary"
    __table_args__ = (
        UniqueConstraint(
            "scope_type",
            "scope_id",
            "metric_key",
            "period_start",
            "period_end",
            name="unique_summary",
        ),
    )

    id: Mapped[int] = mapped_column(BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    scope_type: Mapped[str] = mapped_column(String(32), nullable=False)
    scope_id: Mapped[int] = mapped_column(INTEGER(unsigned=True), nullable=False)
    metric_key: Mapped[str] = mapped_column(String(64), nullable=False)
    metric_value: Mapped[Decimal] = mapped_column(Numeric(16, 4), nullable=False)
    period_start: Mapped[dt.date | None] = mapped_column(Date(), nullable=True)
    period_end: Mapped[dt.date | None] = mapped_column(Date(), nullable=True)
    calculated_at: Mapped[dt.datetime] = mapped_column(DateTime(), nullable=False)
