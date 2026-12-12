from __future__ import annotations

import asyncio
import json
import re
from typing import Any

import httpx

from app.config import settings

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


def _normalize_number(num: int | float) -> int | float:
    if isinstance(num, float) and num.is_integer():
        return int(num)
    return num


def _to_number(value: Any) -> int | float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return _normalize_number(value)
    if isinstance(value, str):
        cleaned = value.strip().replace(",", ".")
        if not cleaned:
            return None
        try:
            num = float(cleaned)
        except ValueError:
            return None
        return _normalize_number(num)
    return None


def _coerce_metric_value(value: Any) -> int | float | str | None:
    if isinstance(value, bool) or value is None:
        return None
    num = _to_number(value)
    if num is not None:
        return num
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return None


def _parse_sticker_data(raw_data: Any) -> Any:
    if isinstance(raw_data, str):
        try:
            return json.loads(raw_data)
        except json.JSONDecodeError:
            return raw_data
    return raw_data


def _extract_sticker_sp(sticker: dict[str, Any]) -> int | float | None:
    name = str(sticker.get("name") or "").strip()
    data = _parse_sticker_data(sticker.get("data"))
    lower_data = {str(k).lower(): v for k, v in data.items()} if isinstance(data, dict) else {}

    for key in ("sp", "storypoints", "story_points"):
        if key in lower_data:
            num = _to_number(lower_data[key])
            if num is not None:
                return num

    name_match = _SP_VALUE_RE.search(name)
    is_sp_sticker = bool(_SP_NAME_RE.match(name) or name_match)
    if not is_sp_sticker:
        return None

    for key in ("value", "points", "amount", "score", "weight", "count"):
        if key in lower_data:
            num = _to_number(lower_data[key])
            if num is not None:
                return num

    if not isinstance(data, dict):
        num = _to_number(data)
        if num is not None:
            return num

    if name_match:
        return _to_number(name_match.group(1) or name_match.group(2))

    return None


def _extract_value_from_sticker_data(data: Any, lower_data: dict[str, Any]) -> Any:
    for key in ("value", "level", "score", "weight", "rating"):
        if key in lower_data and lower_data[key] is not None:
            return lower_data[key]
    if not isinstance(data, dict) and data is not None:
        return data
    return None


def _extract_sticker_complexity_difficulty(
    sticker: dict[str, Any],
) -> tuple[int | float | str | None, int | float | str | None]:
    name = str(sticker.get("name") or "").strip()
    data = _parse_sticker_data(sticker.get("data"))
    lower_data = {str(k).lower(): v for k, v in data.items()} if isinstance(data, dict) else {}

    complexity = _coerce_metric_value(lower_data.get("complexity"))
    difficulty = _coerce_metric_value(lower_data.get("difficulty"))

    comp_match = _COMPLEXITY_NAME_RE.match(name)
    if comp_match and complexity is None:
        raw_val = _extract_value_from_sticker_data(data, lower_data)
        if raw_val is None:
            raw_val = comp_match.group(1) or comp_match.group(2)
        complexity = _coerce_metric_value(raw_val)
        if name.lower().startswith("сложность") and difficulty is None:
            difficulty = complexity

    diff_match = _DIFFICULTY_NAME_RE.match(name)
    if diff_match and difficulty is None:
        raw_val = _extract_value_from_sticker_data(data, lower_data)
        if raw_val is None:
            raw_val = diff_match.group(1) or diff_match.group(2)
        difficulty = _coerce_metric_value(raw_val)

    return complexity, difficulty


class PHPClientError(Exception):
    """Base error for PHP backend client."""


class PHPUnauthorizedError(PHPClientError):
    """Authentication failed in PHP backend (HTTP 401)."""


class PHPForbiddenError(PHPClientError):
    """Access forbidden in PHP backend (HTTP 403)."""


class PHPNotFoundError(PHPClientError):
    """Resource not found in PHP backend (HTTP 404)."""


class PHPTimeoutError(PHPClientError):
    """Request to PHP backend timed out."""


class PHPClient:
    """Async HTTP client for Yii2 PHP backend with timeouts and retries."""

    def __init__(
        self,
        base_url: str,
        timeout: float = 5.0,
        max_retries: int = 3,
        retry_backoff: float = 0.2,
        verify_ssl: bool | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._max_retries = max_retries
        self._retry_backoff = retry_backoff
        self._verify_ssl = settings.php_api_verify_ssl if verify_ssl is None else verify_ssl
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    async def connect(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=httpx.Timeout(self._timeout),
                verify=self._verify_ssl,
                transport=self._transport,
            )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=httpx.Timeout(self._timeout),
                verify=self._verify_ssl,
                transport=self._transport,
            )
        return self._client

    @staticmethod
    def _unwrap_item(data: Any) -> dict[str, Any]:
        if isinstance(data, dict):
            if isinstance(data.get("item"), dict):
                return data["item"]
            if isinstance(data.get("data"), dict):
                return data["data"]
            return data
        return {}

    @staticmethod
    def _unwrap_list(data: Any) -> list[dict[str, Any]]:
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for key in ("items", "data"):
                if isinstance(data.get(key), list):
                    return data[key]
        return []

    async def _request(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        client = self._get_client()
        headers: dict[str, str] = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"

        last_exc: Exception | None = None

        for attempt in range(1, self._max_retries + 1):
            try:
                response = await client.request(
                    method=method,
                    url=path,
                    headers=headers,
                    params=params,
                )

                if response.status_code == 401:
                    raise PHPUnauthorizedError(f"Unauthorized calling PHP API: {path}")

                if response.status_code == 403:
                    raise PHPForbiddenError(f"Forbidden calling PHP API: {path}")

                if response.status_code == 404:
                    raise PHPNotFoundError(f"Resource not found: {path}")

                if response.status_code >= 500:
                    raise httpx.HTTPStatusError(
                        f"PHP server error {response.status_code}",
                        request=response.request,
                        response=response,
                    )

                response.raise_for_status()
                return response.json()

            except (PHPNotFoundError, PHPUnauthorizedError, PHPForbiddenError):
                raise
            except httpx.TimeoutException as exc:
                last_exc = exc
                if attempt == self._max_retries:
                    raise PHPTimeoutError(f"Timeout calling PHP API {path}") from exc
            except (httpx.ConnectError, httpx.HTTPStatusError) as exc:
                last_exc = exc
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500:
                    raise PHPClientError(
                        f"PHP API error {exc.response.status_code}: {path}"
                    ) from exc
                if attempt == self._max_retries:
                    raise PHPClientError(f"Failed calling PHP API {path}: {exc}") from exc

            await asyncio.sleep(self._retry_backoff * attempt)

        raise PHPClientError(f"Unexpected failure calling {path}: {last_exc}")

    # --- Yii2 reference data methods ---

    async def get_user(
        self,
        user_id: int,
        token: str | None = None,
    ) -> dict[str, Any]:
        """GET /users/{id} - user profile details."""
        data = await self._request("GET", f"/users/{user_id}", token=token)
        return self._unwrap_item(data)

    async def get_user_by_passport_id(
        self,
        passport_id: int | str,
        token: str | None = None,
    ) -> dict[str, Any] | None:
        """GET /users?passportId={passportId} — resolve local user by Passport sub."""
        data = await self._request(
            "GET",
            "/users",
            token=token,
            params={"passportId": passport_id},
        )
        users = self._unwrap_list(data)
        target = str(passport_id)
        for user in users:
            pid = user.get("passport_id")
            if pid is None:
                pid = user.get("passportId")
            if pid is not None and str(pid) == target:
                return user
        return users[0] if users else None

    async def get_role(
        self,
        role_id: int,
        token: str | None = None,
    ) -> dict[str, Any]:
        """GET /roles/{id} — system role details (id, name, description)."""
        data = await self._request("GET", f"/roles/{role_id}", token=token)
        return self._unwrap_item(data)

    async def get_projects(
        self,
        token: str | None = None,
    ) -> list[dict[str, Any]]:
        """GET /project - list all projects (follows pagination metadata if present)."""
        data = await self._request("GET", "/project", token=token)
        items = list(self._unwrap_list(data))
        if isinstance(data, dict) and isinstance(data.get("_meta"), dict):
            meta = data["_meta"]
            raw_pages = meta.get("pageCount")
            if raw_pages is None:
                raw_pages = meta.get("pages")
            if isinstance(raw_pages, int) and raw_pages > 1:
                for page_num in range(2, raw_pages + 1):
                    page_data = await self._request(
                        "GET",
                        "/project",
                        token=token,
                        params={"page": page_num},
                    )
                    items.extend(self._unwrap_list(page_data))
        return items

    async def get_project(
        self,
        project_id: int,
        token: str | None = None,
    ) -> dict[str, Any]:
        """GET /project/{id} — project metadata."""
        data = await self._request("GET", f"/project/{project_id}", token=token)
        return self._unwrap_item(data)

    async def get_project_boards(
        self,
        project_id: int,
        token: str | None = None,
    ) -> list[dict[str, Any]]:
        """GET /project/{projectId}/board — list of project boards."""
        data = await self._request("GET", f"/project/{project_id}/board", token=token)
        return self._unwrap_list(data)

    async def get_board(
        self,
        board_id: int,
        token: str | None = None,
    ) -> dict[str, Any]:
        """GET /board/{id} — board metadata."""
        data = await self._request("GET", f"/board/{board_id}", token=token)
        return self._unwrap_item(data)

    async def get_board_columns(
        self,
        board_id: int,
        token: str | None = None,
    ) -> list[dict[str, Any]]:
        """GET /board/{boardId}/column — board columns (including name and isFinal)."""
        data = await self._request("GET", f"/board/{board_id}/column", token=token)
        return self._unwrap_list(data)

    async def get_project_columns(
        self,
        project_id: int,
        token: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch all columns across all boards of a project."""
        boards = await self.get_project_boards(project_id, token=token)
        columns: list[dict[str, Any]] = []
        for board in boards:
            board_id = board.get("id")
            if board_id is not None:
                board_cols = await self.get_board_columns(int(board_id), token=token)
                columns.extend(board_cols)
        return columns

    async def get_project_members(
        self,
        project_id: int,
        token: str | None = None,
    ) -> list[dict[str, Any]]:
        """GET /project/{projectId}/member — project members."""
        data = await self._request("GET", f"/project/{project_id}/member", token=token)
        return self._unwrap_list(data)

    async def get_company(
        self,
        company_id: int,
        token: str | None = None,
    ) -> dict[str, Any]:
        """GET /company/{id} — company metadata."""
        data = await self._request("GET", f"/company/{company_id}", token=token)
        return self._unwrap_item(data)

    async def get_company_members(
        self,
        company_id: int,
        token: str | None = None,
    ) -> list[dict[str, Any]]:
        """GET /company/{companyId}/member — company members."""
        data = await self._request("GET", f"/company/{company_id}/member", token=token)
        return self._unwrap_list(data)

    async def get_task(
        self,
        task_id: int,
        token: str | None = None,
    ) -> dict[str, Any]:
        """GET /task/{id} — task details."""
        data = await self._request("GET", f"/task/{task_id}", token=token)
        return self._unwrap_item(data)

    async def get_task_stickers(
        self,
        task_id: int,
        token: str | None = None,
    ) -> list[dict[str, Any]]:
        """GET /task/{taskId}/sticker — stickers attached to a task."""
        data = await self._request("GET", f"/task/{task_id}/sticker", token=token)
        return self._unwrap_list(data)

    async def get_board_tasks(
        self,
        board_id: int,
        token: str | None = None,
        *,
        include_deleted: bool = False,
    ) -> list[dict[str, Any]]:
        """GET /task?boardId={boardId} — list tasks for a specific board."""
        params: dict[str, Any] = {"boardId": board_id}
        if include_deleted:
            params["includeDeleted"] = "true"
        data = await self._request("GET", "/task", token=token, params=params)
        return self._unwrap_list(data)

    async def get_task_priorities(
        self,
        token: str | None = None,
    ) -> list[dict[str, Any]]:
        """GET /task-priority — priority catalog (id, value, label, color)."""
        data = await self._request("GET", "/task-priority", token=token)
        return self._unwrap_list(data)

    async def get_project_tasks_metadata(
        self,
        project_id: int,
        token: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch project tasks via boards with priorities and sticker-based SP/complexity."""
        boards = await self.get_project_boards(project_id, token=token)

        priorities_by_id: dict[int, dict[str, Any]] = {}
        try:
            for priority in await self.get_task_priorities(token=token):
                if priority.get("id") is not None:
                    priorities_by_id[int(priority["id"])] = priority
        except PHPClientError:
            priorities_by_id = {}

        tasks_metadata: list[dict[str, Any]] = []
        for board in boards:
            board_id = board.get("id")
            if board_id is None:
                continue
            board_tasks = await self.get_board_tasks(int(board_id), token=token)
            for task in board_tasks:
                item = dict(task)
                item.setdefault("projectId", project_id)

                task_id = item.get("id")
                stickers: list[dict[str, Any]] = []
                if task_id is not None:
                    try:
                        stickers = await self.get_task_stickers(int(task_id), token=token)
                    except PHPNotFoundError:
                        stickers = []

                sp_values: list[int | float] = []
                complexity = _coerce_metric_value(item.get("complexity"))
                difficulty = _coerce_metric_value(item.get("difficulty"))

                for sticker in stickers:
                    sp_val = _extract_sticker_sp(sticker)
                    if sp_val is not None:
                        sp_values.append(sp_val)
                    s_comp, s_diff = _extract_sticker_complexity_difficulty(sticker)
                    if complexity is None and s_comp is not None:
                        complexity = s_comp
                    if difficulty is None and s_diff is not None:
                        difficulty = s_diff

                if sp_values:
                    story_points: int | float | None = _normalize_number(
                        round(sum(float(v) for v in sp_values), 6)
                    )
                else:
                    raw_sp = item.get("storyPoints")
                    if raw_sp is None:
                        raw_sp = item.get("story_points")
                    if raw_sp is None:
                        raw_sp = item.get("sp")
                    story_points = _to_number(raw_sp)

                item["stickers"] = stickers
                item["storyPoints"] = story_points
                item["complexity"] = complexity
                item["difficulty"] = difficulty

                priority_id = item.get("priorityId")
                if priority_id is not None and int(priority_id) in priorities_by_id:
                    prio = priorities_by_id[int(priority_id)]
                    item["priorityValue"] = prio.get("value")
                    item["priorityLabel"] = prio.get("label")

                tasks_metadata.append(item)

        return tasks_metadata
