from __future__ import annotations

import asyncio
from typing import Any

import httpx


class PHPClientError(Exception):
    """Базовая ошибка клиента PHP-бэкенда."""


class PHPNotFoundError(PHPClientError):
    """Ресурс не найден в PHP-бэкенде (HTTP 404)."""


class PHPTimeoutError(PHPClientError):
    """Превышен таймаут ожидания ответа от PHP-бэкенда."""


class PHPClient:
    """Асинхронный HTTP-клиент к PHP-бэкенду с таймаутами и ретраями."""

    def __init__(
        self,
        base_url: str,
        timeout: float = 5.0,
        max_retries: int = 3,
        retry_backoff: float = 0.2,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._max_retries = max_retries
        self._retry_backoff = retry_backoff
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    async def connect(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=httpx.Timeout(self._timeout),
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

            except PHPNotFoundError:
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

    # --- Методы получения справочных данных из Yii2 ---

    async def get_project(
        self,
        project_id: int,
        token: str | None = None,
    ) -> dict[str, Any]:
        """GET /project/{id} — метаданные проекта."""
        data = await self._request("GET", f"/project/{project_id}", token=token)
        return self._unwrap_item(data)

    async def get_project_boards(
        self,
        project_id: int,
        token: str | None = None,
    ) -> list[dict[str, Any]]:
        """GET /project/{projectId}/board — список досок проекта."""
        data = await self._request("GET", f"/project/{project_id}/board", token=token)
        return self._unwrap_list(data)

    async def get_board(
        self,
        board_id: int,
        token: str | None = None,
    ) -> dict[str, Any]:
        """GET /board/{id} — метаданные доски."""
        data = await self._request("GET", f"/board/{board_id}", token=token)
        return self._unwrap_item(data)

    async def get_board_columns(
        self,
        board_id: int,
        token: str | None = None,
    ) -> list[dict[str, Any]]:
        """GET /board/{boardId}/column — колонки доски (включая name и isFinal)."""
        data = await self._request("GET", f"/board/{board_id}/column", token=token)
        return self._unwrap_list(data)

    async def get_project_columns(
        self,
        project_id: int,
        token: str | None = None,
    ) -> list[dict[str, Any]]:
        """Возвращает все колонки проекта через его доски."""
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
        """GET /project/{projectId}/member — участники проекта."""
        data = await self._request("GET", f"/project/{project_id}/member", token=token)
        return self._unwrap_list(data)

    async def get_company(
        self,
        company_id: int,
        token: str | None = None,
    ) -> dict[str, Any]:
        """GET /company/{id} — метаданные компании."""
        data = await self._request("GET", f"/company/{company_id}", token=token)
        return self._unwrap_item(data)

    async def get_company_members(
        self,
        company_id: int,
        token: str | None = None,
    ) -> list[dict[str, Any]]:
        """GET /company/{companyId}/member — участники компании."""
        data = await self._request("GET", f"/company/{company_id}/member", token=token)
        return self._unwrap_list(data)

    async def get_task(
        self,
        task_id: int,
        token: str | None = None,
    ) -> dict[str, Any]:
        """GET /task/{id} — данные задачи."""
        data = await self._request("GET", f"/task/{task_id}", token=token)
        return self._unwrap_item(data)

    async def get_project_tasks_metadata(
        self,
        project_id: int,
        token: str | None = None,
    ) -> list[dict[str, Any]]:
        """GET /task?projectId={projectId} — задачи проекта (SP/сложность)."""
        data = await self._request(
            "GET",
            "/task",
            token=token,
            params={"projectId": project_id},
        )
        return self._unwrap_list(data)
