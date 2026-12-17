from __future__ import annotations

import logging
import os
from datetime import UTC, date, datetime
from typing import Any, Generic, Literal, TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException, status
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

from app.config import settings

logger = logging.getLogger(__name__)

T = TypeVar("T")


class CamelModel(BaseModel):
    """Базовая иммутабельная Pydantic-модель."""

    model_config = ConfigDict(frozen=True, populate_by_name=True)


class PaginationMeta(CamelModel):
    """Метаданные пагинации коллекции."""

    total: int
    page: int
    limit: int
    pages: int


class ItemDto(CamelModel, Generic[T]):
    """Обёртка для возврата одного объекта."""

    item: T


class CollectionDto(CamelModel, Generic[T]):
    """Обёртка для возврата непагинированной коллекции объектов."""

    items: list[T]


class PaginatedCollectionDto(CamelModel, Generic[T]):
    """Обёртка для пагинированной коллекции с метаданными."""

    items: list[T]
    meta: PaginationMeta = Field(serialization_alias="_meta")


class ErrorDetail(CamelModel):
    """Тело ошибки внутри ErrorDto."""

    code: int
    message: str
    details: dict[str, Any] | None = None


class ErrorDto(CamelModel):
    """Стандартная обёртка ошибки API."""

    error: ErrorDetail

    @classmethod
    def create(
        cls,
        code: int,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> ErrorDto:
        """Создаёт экземпляр ErrorDto, нормализуя пустой словарь details в None."""
        normalized_details = details if details else None
        return cls(error=ErrorDetail(code=code, message=message, details=normalized_details))


class SuccessDto(CamelModel):
    """Стандартная обёртка успешной операции."""

    message: str = "OK"
    data: Any | None = None


class HealthResponse(CamelModel):
    """Состояние зависимостей аналитического API."""

    status: Literal["ok", "degraded"]
    mysql: Literal["ok", "error"]
    redis: Literal["ok", "error"]


def get_current_analytics_date() -> date:
    """Возвращает текущую дату с учётом настроенного часового пояса сервиса."""
    tz_name = os.getenv("ANALYTICS_TIMEZONE", settings.analytics_timezone).strip()
    if not tz_name:
        return date.today()
    if tz_name.upper() == "UTC":
        return datetime.now(UTC).date()
    try:
        return datetime.now(ZoneInfo(tz_name)).date()
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning(
            "Invalid or unavailable ANALYTICS_TIMEZONE '%s', falling back to local date",
            tz_name,
        )
        return date.today()


def check_period_bounds(period_start: date | None, period_end: date | None) -> None:
    """Проверяет границы периода и выбрасывает ValueError при нарушении."""
    if period_start is None and period_end is None:
        return
    today = get_current_analytics_date()
    if period_start is not None and period_start > today:
        raise ValueError("periodStart cannot be in the future")
    if period_end is not None and period_end > today:
        raise ValueError("periodEnd cannot be in the future")
    if period_start is not None and period_end is not None and period_start > period_end:
        raise ValueError("periodStart cannot be greater than periodEnd")


def validate_period(period_start: date | None, period_end: date | None) -> None:
    """Проверяет корректность периода и выбрасывает HTTP 400 при нарушении границ."""
    try:
        check_period_bounds(period_start, period_end)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc


class PeriodParams(CamelModel):
    """Параметры временного периода с валидацией границ."""

    periodStart: date | None = Field(
        default=None,
        validation_alias=AliasChoices("periodStart", "period_start"),
    )
    periodEnd: date | None = Field(
        default=None,
        validation_alias=AliasChoices("periodEnd", "period_end"),
    )

    @model_validator(mode="after")
    def _validate_period_bounds(self) -> PeriodParams:
        check_period_bounds(self.periodStart, self.periodEnd)
        return self


class PaginationParams(CamelModel):
    """Параметры пагинации."""

    page: int = Field(default=1, ge=1)
    limit: int = Field(default=50, ge=1, le=100)


class ActionsFilterParams(PeriodParams, PaginationParams):
    """Параметры фильтрации журнала действий."""

    userId: int | None = Field(
        default=None,
        ge=1,
        validation_alias=AliasChoices("userId", "user_id"),
    )
    companyId: int | None = Field(
        default=None,
        ge=1,
        validation_alias=AliasChoices("companyId", "company_id"),
    )
    projectId: int | None = Field(
        default=None,
        ge=1,
        validation_alias=AliasChoices("projectId", "project_id"),
    )
    boardId: int | None = Field(
        default=None,
        ge=1,
        validation_alias=AliasChoices("boardId", "board_id"),
    )
    actionType: str | None = Field(
        default=None,
        validation_alias=AliasChoices("actionType", "action_type"),
    )


class RebuildRequest(PeriodParams):
    """Параметры запроса на полный пересчёт аналитики."""

    projectId: int | None = Field(
        default=None,
        ge=1,
        validation_alias=AliasChoices("projectId", "project_id"),
        description="Опциональный ID проекта для локального пересчёта (None — вся система).",
    )
    userId: int | None = Field(
        default=None,
        ge=1,
        validation_alias=AliasChoices("userId", "user_id"),
        description="Не поддерживается RebuildService; при передаче API возвращает 400.",
    )
    force: bool = Field(
        default=False,
        description=(
            "Пересчёт всегда выполняется идемпотентно с перезаписью производных таблиц и "
            "сбросом кэша Redis; при force=true увеличивается таймаут ожидания блокировки."
        ),
    )


class DwellTimeItem(CamelModel):
    """Среднее время нахождения задач в колонке."""

    columnId: int
    columnName: str
    avgDwellSeconds: int | None
    avgDwellHuman: str
    taskCount: int


class DwellTimeResponse(CollectionDto[DwellTimeItem]):
    """Обёртка списка dwell time по колонкам."""


class ActionLogItem(CamelModel):
    """Запись журнала действий пользователей."""

    id: int
    userId: int
    actionType: str
    entityType: str
    entityId: int
    projectId: int | None = None
    boardId: int | None = None
    companyId: int | None = None
    metadata: dict[str, Any] | None = None
    createdAt: datetime

    @field_validator("metadata", mode="before")
    @classmethod
    def normalize_empty_metadata(cls, value: Any) -> Any:
        """PHP сериализует пустой массив как []; в API это пустой объект."""
        return {} if isinstance(value, list) and not value else value


class TaskLoadSnapshot(CamelModel):
    """Срез нагрузки пользователя по задачам."""

    total: int
    active: int
    completed: int


class UserKtuSummaryItem(CamelModel):
    """Запись КТУ пользователя по проекту в сводке."""

    projectId: int
    projectName: str | None = None
    ktu: float


class UserSummaryItem(CamelModel):
    """Сводка аналитики по пользователю."""

    userId: int
    totalActions: int
    actionsByType: dict[str, int]
    taskLoad: TaskLoadSnapshot
    activeProjects: int
    companies: int
    ktuSummary: list[UserKtuSummaryItem]
    periodStart: date | None = None
    periodEnd: date | None = None


class UserSummaryResponse(ItemDto[UserSummaryItem]):
    """Обёртка ответа сводки пользователя."""


class UserActionsResponse(PaginatedCollectionDto[ActionLogItem]):
    """Пагинированный ответ действий пользователя."""


class UserTaskLoadDayItem(CamelModel):
    """Дневной срез нагрузки пользователя по задачам."""

    date: date
    projectId: int | None = None
    totalTasks: int
    activeTasks: int
    completedTasks: int


class UserTaskLoadItem(CamelModel):
    """Нагрузка пользователя по задачам."""

    userId: int
    current: TaskLoadSnapshot
    avgTotalTasks: float
    avgActiveTasks: float
    avgCompletedTasks: float
    history: list[UserTaskLoadDayItem] = Field(default_factory=list)
    periodStart: date | None = None
    periodEnd: date | None = None


class UserTaskLoadResponse(ItemDto[UserTaskLoadItem]):
    """Обёртка ответа нагрузки пользователя по задачам."""


class UserProjectsItem(CamelModel):
    """Количество активных проектов и доступных досок пользователя."""

    userId: int
    activeProjects: int
    accessibleBoards: int
    projectIds: list[int] = Field(default_factory=list)


class UserProjectsResponse(ItemDto[UserProjectsItem]):
    """Обёртка ответа по проектам пользователя."""


class UserCompanyRoleItem(CamelModel):
    """Участие пользователя в компании и его роль."""

    companyId: int
    companyName: str | None = None
    role: str | None = None


class UserCompaniesItem(CamelModel):
    """Количество компаний пользователя и распределение ролей."""

    userId: int
    companiesCount: int
    rolesDistribution: dict[str, int] = Field(default_factory=dict)
    companies: list[UserCompanyRoleItem] = Field(default_factory=list)


class UserCompaniesResponse(ItemDto[UserCompaniesItem]):
    """Обёртка ответа по компаниям пользователя."""


class ProjectSummaryItem(CamelModel):
    """Сводная аналитика по проекту за период."""

    projectId: int
    totalTasks: int
    activeTasks: int
    completedTasks: int
    deletedTasks: int = 0
    conversionRate: float
    avgTaskLifetimeSeconds: int | None
    totalActions: int
    actionsByType: dict[str, int]
    periodStart: date | None
    periodEnd: date | None


class ProjectSummaryResponse(ItemDto[ProjectSummaryItem]):
    """Обёртка ответа сводки по проекту."""


class ProjectKtuItem(CamelModel):
    """Запись расчёта КТУ участника в проекте."""

    userId: int
    projectId: int
    userSpSum: float
    totalSpSum: float
    ktuValue: float
    periodStart: date
    periodEnd: date


class ProjectKtuResponse(CollectionDto[ProjectKtuItem]):
    """Обёртка списка КТУ участников проекта."""


class UserKtuItem(CamelModel):
    """Запись КТУ пользователя по конкретному проекту."""

    userId: int
    projectId: int
    projectName: str | None = None
    userSpSum: float
    totalSpSum: float
    ktuValue: float
    periodStart: date
    periodEnd: date


class UserKtuResponse(CollectionDto[UserKtuItem]):
    """Обёртка списка КТУ пользователя по всем проектам."""


class BoardSummaryItem(CamelModel):
    """Сводная аналитика по доске за период."""

    boardId: int
    totalTasks: int
    activeTasks: int
    completedTasks: int
    deletedTasks: int = 0
    conversionRate: float
    avgTaskLifetimeSeconds: int | None
    totalActions: int
    actionsByType: dict[str, int]
    periodStart: date | None
    periodEnd: date | None


class BoardSummaryResponse(ItemDto[BoardSummaryItem]):
    """Обёртка ответа сводки по доске."""


class CompanySummaryItem(CamelModel):
    """Сводная аналитика по компании за выбранный период."""

    companyId: int
    companyName: str | None = None
    membersCount: int
    totalTasks: int
    activeTasks: int
    completedTasks: int
    deletedTasks: int = 0
    totalActions: int
    actionsByType: dict[str, int]
    rolesDistribution: dict[str, int]
    periodStart: date | None
    periodEnd: date | None


class CompanySummaryResponse(ItemDto[CompanySummaryItem]):
    """Обёртка ответа сводки по компании."""


class CompanyMemberAnalyticsItem(CamelModel):
    """Аналитика активности и средней нагрузки участника компании."""

    userId: int
    role: str | None = None
    totalActions: int
    actionsByType: dict[str, int]
    avgTotalTasks: float
    avgActiveTasks: float
    avgCompletedTasks: float


class CompanyMembersResponse(CollectionDto[CompanyMemberAnalyticsItem]):
    """Обёртка списка аналитики участников компании."""


class SystemSummaryItem(CamelModel):
    """Глобальная аналитическая сводка по всей системе."""

    totalActions: int
    actionsByType: dict[str, int]
    totalTasks: int
    activeTasks: int
    completedTasks: int
    deletedTasks: int = 0
    activeUsers: int
    activeProjects: int
    activeCompanies: int
    avgDwellSeconds: int | None
    avgDwellHuman: str | None
    periodStart: date | None
    periodEnd: date | None


class SystemSummaryResponse(ItemDto[SystemSummaryItem]):
    """Обёртка ответа системной сводки."""


class SystemActionsResponse(PaginatedCollectionDto[ActionLogItem]):
    """Пагинированный ответ списка действий по системе."""


class RebuildResultItem(CamelModel):
    """Результат полного пересчёта аналитики."""

    status: str
    processedEvents: int
    dwellTimeRecords: int = 0
    taskLoadRecords: int = 0
    ktuRecords: int = 0
    summaryRecords: int = 0
    startedAt: datetime
    finishedAt: datetime


class RebuildResponse(ItemDto[RebuildResultItem]):
    """Обёртка ответа пересчёта аналитики."""


class RebuildAcceptedItem(CamelModel):
    """Статус принятой в фоновую обработку задачи пересчёта аналитики."""

    jobId: str
    status: str = "accepted"
    message: str = "Analytics rebuild scheduled"
    projectId: int | None = None
    periodStart: date | None = None
    periodEnd: date | None = None
    acceptedAt: datetime


class RebuildAcceptedResponse(ItemDto[RebuildAcceptedItem]):
    """Обёртка ответа 202 Accepted при постановке пересчёта в фоновую очередь."""


def format_dwell_human(seconds: int | float | None, is_final: bool = False) -> str:
    """Форматирует время пребывания задачи в колонке в человекочитаемый вид."""
    if is_final or seconds is None:
        return "final"

    total_seconds = max(0, int(round(seconds)))
    if total_seconds < 60:
        return f"{total_seconds} sec"

    minutes = total_seconds // 60
    if minutes < 60:
        return f"{minutes} min"

    hours = total_seconds // 3600
    if hours < 24:
        return f"{hours} hour" if hours == 1 else f"{hours} hours"

    days = total_seconds // 86400
    return f"{days} day" if days == 1 else f"{days} days"
