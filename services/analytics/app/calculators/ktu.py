import calendar
import datetime as dt
import json
import math
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from app.infrastructure.db import KtuRecordModel
from app.infrastructure.php_client import PHPClient
from app.infrastructure.repositories import KtuRepository
from app.schemas import ProjectKtuItem

__all__ = [
    "KtuCalculator",
    "KtuRecordDto",
    "extract_task_sp",
    "resolve_ktu_period",
]

_TWO_PLACES = Decimal("0.01")
_HUNDRED = Decimal("100")
_ZERO = Decimal("0")
_ZERO_Q = Decimal("0.00")
_MAX_KTU = Decimal("100.00")

_SP_NAME_RE = re.compile(r"^(?:sp|story[\s_-]*points?)$", re.IGNORECASE)
_SP_VALUE_RE = re.compile(
    r"(?:(?:^|[\s:=-])(?:sp|story[\s_-]*points?)\s*[:=\-]?\s*(\d+(?:[.,]\d+)?)"
    r"|(\d+(?:[.,]\d+)?)\s*(?:sp|story[\s_-]*points?)(?:\b|$))",
    re.IGNORECASE,
)
_COMPLEXITY_NAME_RE = re.compile(
    r"^(?:complexity|сложность)(?:\s*[:=\-]\s*(.+)|\s+(\S+))?$",
    re.IGNORECASE,
)
_DIFFICULTY_NAME_RE = re.compile(
    r"^difficulty(?:\s*[:=\-]\s*(.+)|\s+(\S+))?$",
    re.IGNORECASE,
)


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
    ref = reference_date or dt.datetime.now(dt.UTC).date()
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
        if not math.isfinite(value) or value <= 0:
            return None
        return Decimal(str(value))
    if isinstance(value, str):
        cleaned = value.strip().replace(",", ".")
        if not cleaned:
            return None
        try:
            dec = Decimal(cleaned)
        except InvalidOperation:
            return None
        return dec if dec.is_finite() and dec > _ZERO else None
    return None


def _parse_sticker_data(raw_data: Any) -> Any:
    """Распарсивает JSON-строку поля data стикера, если это валидный JSON."""
    if isinstance(raw_data, str):
        try:
            return json.loads(raw_data)
        except json.JSONDecodeError:
            return raw_data
    return raw_data


def _extract_sticker_sp(sticker: Mapping[str, Any]) -> Decimal | None:
    """Извлекает числовое значение SP из одного стикера задачи."""
    name = str(sticker.get("name") or "").strip()
    data = _parse_sticker_data(sticker.get("data"))
    lower_data = {str(k).lower(): v for k, v in data.items()} if isinstance(data, Mapping) else {}

    for key in ("sp", "storypoints", "story_points"):
        if key in lower_data:
            val = _to_positive_decimal(lower_data[key])
            if val is not None:
                return val

    name_match = _SP_VALUE_RE.search(name)
    if not (_SP_NAME_RE.match(name) or name_match):
        return None

    for key in ("value", "points", "amount", "score", "weight", "count"):
        if key in lower_data:
            val = _to_positive_decimal(lower_data[key])
            if val is not None:
                return val

    if not isinstance(data, Mapping):
        val = _to_positive_decimal(data)
        if val is not None:
            return val

    if name_match is not None:
        return _to_positive_decimal(name_match.group(1) or name_match.group(2))
    return None


def _extract_sticker_complexity(sticker: Mapping[str, Any]) -> Decimal | None:
    """Извлекает числовое значение complexity / difficulty из стикера."""
    name = str(sticker.get("name") or "").strip()
    data = _parse_sticker_data(sticker.get("data"))
    lower_data = {str(k).lower(): v for k, v in data.items()} if isinstance(data, Mapping) else {}

    for key in ("complexity", "difficulty"):
        val = _to_positive_decimal(lower_data.get(key))
        if val is not None:
            return val

    match = _COMPLEXITY_NAME_RE.match(name) or _DIFFICULTY_NAME_RE.match(name)
    if match is None:
        return None

    for key in ("value", "level", "score", "weight", "rating"):
        val = _to_positive_decimal(lower_data.get(key))
        if val is not None:
            return val

    if not isinstance(data, Mapping):
        val = _to_positive_decimal(data)
        if val is not None:
            return val

    return _to_positive_decimal(match.group(1) or match.group(2))


def extract_task_sp(task: Mapping[str, Any]) -> Decimal | None:
    """Возвращает вес задачи (сумма SP-стикеров или complexity/difficulty) либо None.

    Мягко удалённые задачи и задачи без положительного SP/сложности возвращают None
    и полностью исключаются из расчёта КТУ.
    """
    if bool(task.get("deletedAt")) or bool(task.get("deleted_at")):
        return None

    raw_stickers = task.get("stickers")
    stickers: list[Mapping[str, Any]] = []
    if isinstance(raw_stickers, Sequence) and not isinstance(raw_stickers, (str, bytes)):
        stickers = [s for s in raw_stickers if isinstance(s, Mapping)]

    sp_sum = _ZERO
    for sticker in stickers:
        sticker_sp = _extract_sticker_sp(sticker)
        if sticker_sp is not None:
            sp_sum += sticker_sp
    if sp_sum > _ZERO:
        return sp_sum

    for key in ("storyPoints", "story_points", "sp"):
        direct_sp = _to_positive_decimal(task.get(key))
        if direct_sp is not None:
            return direct_sp

    for key in ("complexity", "difficulty"):
        direct_comp = _to_positive_decimal(task.get(key))
        if direct_comp is not None:
            return direct_comp

    for sticker in stickers:
        sticker_comp = _extract_sticker_complexity(sticker)
        if sticker_comp is not None:
            return sticker_comp

    return None


def _extract_int(mapping: Mapping[str, Any], *keys: str) -> int | None:
    """Извлекает целое число по первому найденному ключу."""
    for key in keys:
        value = mapping.get(key)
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


def _extract_date(mapping: Mapping[str, Any], *keys: str) -> dt.date | None:
    """Извлекает дату (UTC) по первому валидному ключу из словаря."""
    for key in keys:
        value = mapping.get(key)
        if value is None or isinstance(value, bool):
            continue
        if isinstance(value, dt.datetime):
            if value.tzinfo is not None:
                value = value.astimezone(dt.UTC)
            return value.date()
        if isinstance(value, dt.date):
            return value
        if isinstance(value, (int, float)):
            if not math.isfinite(value):
                continue
            try:
                return dt.datetime.fromtimestamp(value, tz=dt.UTC).date()
            except (ValueError, OverflowError, OSError):
                continue
        if isinstance(value, str) and value.strip():
            raw = value.strip().replace("Z", "+00:00")
            try:
                parsed_dt = dt.datetime.fromisoformat(raw)
            except ValueError:
                try:
                    return dt.date.fromisoformat(raw[:10])
                except ValueError:
                    continue
            if parsed_dt.tzinfo is not None:
                parsed_dt = parsed_dt.astimezone(dt.UTC)
            return parsed_dt.date()
    return None


def _is_task_completed(task: Mapping[str, Any], final_ids: frozenset[int]) -> bool:
    """Определяет, находится ли задача в финальной колонке (завершена)."""
    column_id = _extract_int(task, "columnId", "column_id")
    if column_id is not None and column_id in final_ids:
        return True
    for key in ("isCompleted", "is_completed", "isFinal", "is_final"):
        flag = task.get(key)
        if isinstance(flag, bool) and flag:
            return True
    return False


def _is_task_in_period(
    task: Mapping[str, Any],
    *,
    is_completed: bool,
    period_start: dt.date,
    period_end: dt.date,
) -> bool:
    """Проверяет попадание задачи в период [period_start, period_end]."""
    completed_date = _extract_date(task, "completedAt", "completed_at")
    updated_date = _extract_date(task, "updatedAt", "updated_at")
    created_date = _extract_date(task, "createdAt", "created_at")

    if completed_date is None and updated_date is None and created_date is None:
        return True

    if is_completed:
        ref_date = completed_date or updated_date or created_date
        return ref_date is not None and period_start <= ref_date <= period_end

    if created_date is not None and period_start <= created_date <= period_end:
        return True
    return updated_date is not None and period_start <= updated_date <= period_end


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
            assignee_id = _extract_int(
                task,
                "assignedTo",
                "assigned_to",
                "assigneeId",
                "assignee_id",
                "userId",
                "user_id",
            )
            if assignee_id is not None:
                user_sp.setdefault(assignee_id, _ZERO)
                if completed:
                    user_sp[assignee_id] += weight

        if total_sp <= _ZERO:
            if persist:
                await self._repository.delete_by_project_period(
                    project_id=project_id,
                    period_start=start,
                    period_end=end,
                )
                if auto_commit:
                    await self._repository.commit()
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
            for item in results:
                await self._repository.upsert_ktu(
                    user_id=item.user_id,
                    project_id=item.project_id,
                    period_start=item.period_start,
                    period_end=item.period_end,
                    user_sp_sum=item.user_sp_sum,
                    total_sp_sum=item.total_sp_sum,
                    ktu_value=item.ktu_value,
                    calculated_at=item.calculated_at,
                )
            await self._repository.delete_by_project_period(
                project_id=project_id,
                period_start=start,
                period_end=end,
                exclude_user_ids=[item.user_id for item in results],
            )
            if auto_commit:
                await self._repository.commit()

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
        """Загружает колонки и задачи проекта из PHP API и рассчитывает КТУ."""
        if self._php_client is None:
            raise RuntimeError("PHPClient is required for calculate_for_project")

        columns = await self._php_client.get_project_columns(project_id, token=token)
        final_column_ids: set[int] = set()
        for col in columns:
            col_id = _extract_int(col, "id")
            if col_id is None:
                continue
            raw_final = col["isFinal"] if "isFinal" in col else col.get("is_final", False)
            if bool(raw_final):
                final_column_ids.add(col_id)

        tasks = await self._php_client.get_project_tasks_metadata(project_id, token=token)
        return await self.calculate_from_tasks(
            project_id=project_id,
            tasks=tasks,
            final_column_ids=final_column_ids,
            period_start=period_start,
            period_end=period_end,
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
        """Читает сохранённые записи КТУ по проекту за период."""
        rows = await self._repository.get_by_project(
            project_id=project_id,
            period_start=period_start,
            period_end=period_end,
        )
        return [KtuRecordDto.from_model(row) for row in rows]

    async def get_by_user(
        self,
        user_id: int,
        *,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
    ) -> list[KtuRecordDto]:
        """Читает сохранённые записи КТУ пользователя по всем проектам."""
        rows = await self._repository.get_by_user(
            user_id=user_id,
            period_start=period_start,
            period_end=period_end,
        )
        return [KtuRecordDto.from_model(row) for row in rows]
