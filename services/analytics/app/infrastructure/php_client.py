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

    # --- Методы получения справочных данных из ядра ---

    async def get_project(
        self,
        project_id: int,
        token: str | None = None,
    ) -> dict[str, Any]:
        """Возвращает метаданные проекта (название и основные поля)."""
        return await self._request("GET", f"/api/v1/projects/{project_id}", token=token)

    async def get_project_columns(
        self,
        project_id: int,
        token: str | None = None,
    ) -> list[dict[str, Any]]:
        """Возвращает колонки проекта, включая флаг финальной колонки (is_final)."""
        data = await self._request(
            "GET", f"/api/v1/projects/{project_id}/columns", token=token
        )
        return data if isinstance(data, list) else data.get("items", [])

    async def get_project_tasks_metadata(
        self,
        project_id: int,
        token: str | None = None,
    ) -> list[dict[str, Any]]:
        """Возвращает справочные поля задач (SP-стикеры, complexity/difficulty)."""
        data = await self._request(
            "GET", f"/api/v1/projects/{project_id}/tasks", token=token
        )
        return data if isinstance(data, list) else data.get("items", [])

    async def get_project_members(
        self,
        project_id: int,
        token: str | None = None,
    ) -> list[dict[str, Any]]:
        """Возвращает список участников проекта."""
        data = await self._request(
            "GET", f"/api/v1/projects/{project_id}/members", token=token
        )
        return data if isinstance(data, list) else data.get("items", [])

    async def get_company_members(
        self,
        company_id: int,
        token: str | None = None,
    ) -> list[dict[str, Any]]:
        """Возвращает список участников компании."""
        data = await self._request(
            "GET", f"/api/v1/companies/{company_id}/members", token=token
        )
        return data if isinstance(data, list) else data.get("items", [])