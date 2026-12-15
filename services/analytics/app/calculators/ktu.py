import calendar
import datetime as dt
import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from app.infrastructure.db import KtuRecordModel
from app.infrastructure.php_client import PHPClient, PHPNotFoundError
from app.infrastructure.repositories import KtuRepository, KtuUpsertPayload
from app.schemas import ProjectKtuItem, get_current_analytics_date

__all__ = [
    "KtuCalculator",
    "KtuRecordDto",
    "extract_task_sp",
    "resolve_ktu_period",
]

logger = logging.getLogger(__name__)

_TWO_PLACES = Decimal("0.01")
_HUNDRED = Decimal("100")
_ZERO = Decimal("0")
_ZERO_Q = Decimal("0.00")
_MAX_KTU = Decimal("100.00")

_SP_STICKER_NAME = "SP"
_COMPLEXITY_STICKER_NAME = "complexity"
_DIFFICULTY_STICKER_NAME = "difficulty"


@dataclass(frozen=True)
class KtuRecordDto:
    """Результат расчёта КТУ участника проекта за период."""

    user_id: int
    project_id: int
    period_start: dt.date
    period_end: dt.date
    user_sp_sum: Decimal
    total_sp_sum: Decimal
    ktu_value: Decimal
    calculated_at: dt.datetime

    def to_schema(self) -> ProjectKtuItem:
        """Преобразует DTO калькулятора в Pydantic-схему ответа API."""
        return ProjectKtuItem(
            userId=self.user_id,
            projectId=self.project_id,
            userSpSum=float(self.user_sp_sum),
            totalSpSum=float(self.total_sp_sum),
            ktuValue=float(self.ktu_value),
            periodStart=self.period_start,
            periodEnd=self.period_end,
        )

    @classmethod
    def from_model(cls, model: KtuRecordModel) -> "KtuRecordDto":
        """Создаёт DTO из ORM-модели KtuRecordModel."""
        return cls(
            user_id=model.user_id,
            project_id=model.project_id,
            period_start=model.period_start,
            period_end=model.period_end,
            user_sp_sum=Decimal(model.user_sp_sum).quantize(_TWO_PLACES, rounding=ROUND_HALF_UP),
            total_sp_sum=Decimal(model.total_sp_sum).quantize(_TWO_PLACES, rounding=ROUND_HALF_UP),
            ktu_value=Decimal(model.ktu_value).quantize(_TWO_PLACES, rounding=ROUND_DOWN),
            calculated_at=model.calculated_at,
        )


def resolve_ktu_period(
    period_start: dt.date | None = None,
    period_end: dt.date | None = None,
    *,
    reference_date: dt.date | None = None,
) -> tuple[dt.date, dt.date]:
    """Возвращает границы периода расчёта КТУ (по умолчанию — текущий календарный месяц)."""
    ref = reference_date or get_current_analytics_date()
    if period_start is None and period_end is None:
        last_day = calendar.monthrange(ref.year, ref.month)[1]
        return ref.replace(day=1), ref.replace(day=last_day)
    if period_start is None and period_end is not None:
        return period_end.replace(day=1), period_end
    if period_start is not None and period_end is None:
        last_day = calendar.monthrange(period_start.year, period_start.month)[1]
        return period_start, period_start.replace(day=last_day)

    assert period_start is not None and period_end is not None
    if period_start > period_end:
        raise ValueError("period_start must be <= period_end")
    return period_start, period_end


def _normalize_datetime(value: dt.datetime | None) -> dt.datetime:
    """Приводит datetime к naive UTC с точностью до секунд."""
    if value is None:
        return dt.datetime.now(dt.UTC).replace(tzinfo=None, microsecond=0)
    if value.tzinfo is not None:
        value = value.astimezone(dt.UTC).replace(tzinfo=None)
    return value.replace(microsecond=0)


def _to_positive_decimal(value: Any) -> Decimal | None:
    """Преобразует значение в положительный Decimal или возвращает None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() and value > _ZERO else None
    if isinstance(value, int):
        dec = Decimal(value)
        return dec if dec > _ZERO else None
    if isinstance(value, float):
        try:
            dec = Decimal(str(value))
        except InvalidOperation:
            return None
        return dec if dec.is_finite() and dec > _ZERO else None
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            dec = Decimal(cleaned)
        except InvalidOperation:
            return None
        return dec if dec.is_finite() and dec > _ZERO else None
    return None


def _extract_sticker_value(sticker: Mapping[str, Any], expected_name: str) -> Decimal | None:
    """Извлекает число из стикера формата {'name': expected_name, 'data': {'value': N > 0}}."""
    name = sticker.get("name")
    if not isinstance(name, str) or name.strip() != expected_name:
        return None
    data = sticker.get("data")
    if not isinstance(data, Mapping):
        return None
    return _to_positive_decimal(data.get("value"))


def extract_task_sp(task: Mapping[str, Any]) -> Decimal | None:
    """Возвращает вес задачи из стикеров TaskDto или None.

    Детерминированный приоритет источников (не зависит от порядка стикеров в массиве):
    1. Сумма всех стикеров формата {"name": "SP", "data": {"value": N > 0}}.
    2. Стикер формата {"name": "complexity", "data": {"value": N > 0}}.
    3. Стикер формата {"name": "difficulty", "data": {"value": N > 0}}.

    Мягко удалённые задачи (deletedAt) и задачи без валидного стикера возвращают None
    и полностью исключаются из расчёта КТУ.
    """
    if task.get("deletedAt"):
        return None

    raw_stickers = task.get("stickers")
    if not isinstance(raw_stickers, Sequence) or isinstance(raw_stickers, (str, bytes)):
        return None

    sp_sum = _ZERO
    complexity_val: Decimal | None = None
    difficulty_val: Decimal | None = None

    for sticker in raw_stickers:
        if not isinstance(sticker, Mapping):
            continue
        sp_val = _extract_sticker_value(sticker, _SP_STICKER_NAME)
        if sp_val is not None:
            sp_sum += sp_val
            continue
        if complexity_val is None:
            complexity_val = _extract_sticker_value(sticker, _COMPLEXITY_STICKER_NAME)
        if difficulty_val is None:
            difficulty_val = _extract_sticker_value(sticker, _DIFFICULTY_STICKER_NAME)

    if sp_sum > _ZERO:
        return sp_sum
    if complexity_val is not None:
        return complexity_val
    return difficulty_val


def _extract_int(mapping: Mapping[str, Any], key: str) -> int | None:
    """Извлекает целое число по точному ключу."""
    value = mapping.get(key)
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _parse_optional_date(mapping: Mapping[str, Any], key: str) -> tuple[bool, dt.date | None]:
    """Разбирает поле даты TaskDto. Возвращает (поле_передано, дата_UTC_или_None)."""
    if key not in mapping:
        return False, None
    value = mapping[key]
    if value is None:
        return False, None
    if isinstance(value, str) and not value.strip():
        return False, None
    if isinstance(value, bool):
        return True, None
    if isinstance(value, dt.datetime):
        if value.tzinfo is not None:
            value = value.astimezone(dt.UTC)
        return True, value.date()
    if isinstance(value, dt.date):
        return True, value
    if isinstance(value, str):
        raw = value.strip().replace("Z", "+00:00")
        try:
            parsed_dt = dt.datetime.fromisoformat(raw)
        except ValueError:
            try:
                return True, dt.date.fromisoformat(raw)
            except ValueError:
                return True, None
        if parsed_dt.tzinfo is not None:
            parsed_dt = parsed_dt.astimezone(dt.UTC)
        return True, parsed_dt.date()
    return True, None


def _is_task_completed(task: Mapping[str, Any], final_ids: frozenset[int]) -> bool:
    """Определяет, находится ли задача в финальной колонке."""
    column_id = _extract_int(task, "columnId")
    return column_id is not None and column_id in final_ids


def _is_task_in_period(
    task: Mapping[str, Any],
    *,
    is_completed: bool,
    period_start: dt.date,
    period_end: dt.date,
) -> bool:
    """Проверяет попадание задачи в период [period_start, period_end].

    - Для завершённых задач используется дата фактического завершения (completedAt, если передана
      из dwell_time/rebuild, иначе updatedAt, иначе createdAt): она должна лежать в периоде.
    - Для незавершённых задач по п. 3.4 ТЗ задача входит в знаменатель периода, если она уже
      существовала к концу периода (createdAt <= period_end), даже если в этом месяце не менялась.
    - Невалидные строки дат и задачи без дат в период не попадают.
    """
    completed_present, completed_date = _parse_optional_date(task, "completedAt")
    updated_present, updated_date = _parse_optional_date(task, "updatedAt")
    created_present, created_date = _parse_optional_date(task, "createdAt")

    if (
        (completed_present and completed_date is None)
        or (updated_present and updated_date is None)
        or (created_present and created_date is None)
    ):
        return False

    if is_completed:
        ref_date = completed_date or updated_date or created_date
        return ref_date is not None and period_start <= ref_date <= period_end

    if created_date is not None:
        return created_date <= period_end
    if updated_date is not None:
        return updated_date <= period_end
    return False


class KtuCalculator:
    """Калькулятор коэффициента трудового участия (КТУ) участников проекта."""

    def __init__(
        self,
        repository: KtuRepository,
        php_client: PHPClient | None = None,
    ) -> None:
        """Инициализирует калькулятор репозиторием КТУ и опциональным PHPClient."""
        self._repository = repository
        self._php_client = php_client

    async def calculate_from_tasks(
        self,
        *,
        project_id: int,
        tasks: Sequence[Mapping[str, Any]],
        final_column_ids: Collection[int],
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
        member_ids: Collection[int] | None = None,
        persist: bool = True,
        auto_commit: bool = True,
        calculated_at: dt.datetime | None = None,
    ) -> list[KtuRecordDto]:
        """Рассчитывает КТУ участников по списку задач проекта и сохраняет в БД.

        Формула: KTU(u, p, t) = sum(SP завершённых задач u) / sum(SP всех задач p) * 100%.
        Задачи без SP и complexity/difficulty исключаются. При total_sp == 0 возвращает [].
        Округление ROUND_DOWN математически гарантирует сумму КТУ <= 100.00%.
        """
        start, end = resolve_ktu_period(period_start, period_end)
        calc_dt = _normalize_datetime(calculated_at)
        final_ids = frozenset(final_column_ids)

        total_sp = _ZERO
        user_sp: dict[int, Decimal] = {int(uid): _ZERO for uid in (member_ids or ())}

        for task in tasks:
            weight = extract_task_sp(task)
            if weight is None:
                continue

            completed = _is_task_completed(task, final_ids)
            if not _is_task_in_period(
                task,
                is_completed=completed,
                period_start=start,
                period_end=end,
            ):
                continue

            total_sp += weight
            assignee_id = _extract_int(task, "assignedTo")
            if assignee_id is not None:
                user_sp.setdefault(assignee_id, _ZERO)
                if completed:
                    user_sp[assignee_id] += weight

        if total_sp <= _ZERO:
            if persist:
                await self._repository.replace_project_period(
                    project_id=project_id,
                    period_start=start,
                    period_end=end,
                    records=(),
                    commit=auto_commit,
                )
            return []

        total_sp_q = total_sp.quantize(_TWO_PLACES, rounding=ROUND_HALF_UP)
        results: list[KtuRecordDto] = []
        for uid, raw_user_sp in user_sp.items():
            raw_ktu = ((raw_user_sp / total_sp) * _HUNDRED).quantize(
                _TWO_PLACES,
                rounding=ROUND_DOWN,
            )
            ktu_value = min(max(raw_ktu, _ZERO_Q), _MAX_KTU)
            user_sp_q = raw_user_sp.quantize(_TWO_PLACES, rounding=ROUND_HALF_UP)
            results.append(
                KtuRecordDto(
                    user_id=uid,
                    project_id=project_id,
                    period_start=start,
                    period_end=end,
                    user_sp_sum=user_sp_q,
                    total_sp_sum=total_sp_q,
                    ktu_value=ktu_value,
                    calculated_at=calc_dt,
                ),
            )

        results.sort(key=lambda item: (-item.ktu_value, item.user_id))

        if persist:
            await self._repository.replace_project_period(
                project_id=project_id,
                period_start=start,
                period_end=end,
                records=[
                    KtuUpsertPayload(
                        user_id=item.user_id,
                        user_sp_sum=item.user_sp_sum,
                        total_sp_sum=item.total_sp_sum,
                        ktu_value=item.ktu_value,
                        calculated_at=item.calculated_at,
                    )
                    for item in results
                ],
                commit=auto_commit,
            )

        return results

    async def calculate_for_project(
        self,
        project_id: int,
        *,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
        token: str | None = None,
        persist: bool = True,
        auto_commit: bool = True,
        calculated_at: dt.datetime | None = None,
    ) -> list[KtuRecordDto]:
        """Загружает колонки, участников и задачи проекта из PHP API и рассчитывает КТУ."""
        if self._php_client is None:
            raise RuntimeError("PHPClient is required for calculate_for_project")

        columns = await self._php_client.get_project_columns(project_id, token=token)
        final_column_ids: set[int] = set()
        for col in columns:
            col_id = _extract_int(col, "id")
            if col_id is not None and bool(col.get("isFinal", False)):
                final_column_ids.add(col_id)

        tasks = await self._php_client.get_project_tasks_metadata(project_id, token=token)

        member_ids: set[int] = set()
        try:
            members = await self._php_client.get_project_members(project_id, token=token)
        except PHPNotFoundError:
            logger.warning(
                "Project members endpoint returned 404 for project_id=%d; "
                "calculating without zero-task members",
                project_id,
            )
            members = []

        for member in members:
            member_user_id = _extract_int(member, "userId")
            if member_user_id is not None:
                member_ids.add(member_user_id)

        return await self.calculate_from_tasks(
            project_id=project_id,
            tasks=tasks,
            final_column_ids=final_column_ids,
            period_start=period_start,
            period_end=period_end,
            member_ids=member_ids or None,
            persist=persist,
            auto_commit=auto_commit,
            calculated_at=calculated_at,
        )

    async def get_by_project(
        self,
        project_id: int,
        *,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
    ) -> list[KtuRecordDto]:
        """Читает сохранённые записи КТУ по проекту за период (по умолчанию — текущий месяц)."""
        start, end = resolve_ktu_period(period_start, period_end)
        rows = await self._repository.get_by_project(
            project_id=project_id,
            period_start=start,
            period_end=end,
        )
        return [KtuRecordDto.from_model(row) for row in rows]

    async def get_by_user(
        self,
        user_id: int,
        *,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
    ) -> list[KtuRecordDto]:
        """Читает сохранённые записи КТУ пользователя по всем проектам (по умолчанию — месяц)."""
        start, end = resolve_ktu_period(period_start, period_end)
        rows = await self._repository.get_by_user(
            user_id=user_id,
            period_start=start,
            period_end=end,
        )
        return [KtuRecordDto.from_model(row) for row in rows]
