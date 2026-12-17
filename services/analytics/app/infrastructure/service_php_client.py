"""Restricted PHP read client for trusted analytics background jobs only."""

import os
import re
from typing import Any

from app.infrastructure.php_client import PHPClient, PHPClientError


class ServicePHPClient(PHPClient):
    """Translate supported reads to the authenticated, read-only analytics endpoint."""

    def __init__(self, base_url: str, *, service_key: str, verify_ssl: bool | None = None) -> None:
        super().__init__(base_url, verify_ssl=verify_ssl)
        if len(service_key) < 32:
            raise ValueError("ANALYTICS_SERVICE_KEY must contain at least 32 characters")
        self._service_key = service_key

    async def _request(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        if method != "GET":
            raise PHPClientError("Analytics service client only supports reads")
        routes = (
            (r"/project/(\d+)/board", "boards"),
            (r"/project/(\d+)/member", "members"),
            (r"/project/(\d+)", "project"),
            (r"/board/(\d+)/column", "columns"),
            (r"/board/(\d+)", "board"),
            (r"/company/(\d+)/member", "company-members"),
            (r"/company/(\d+)", "company"),
            (r"/task/(\d+)/sticker", "stickers"),
            (r"/task/(\d+)", "task"),
            (r"/roles/(\d+)", "role"),
        )
        resource: str | None = None
        resource_id: int | None = None
        for pattern, name in routes:
            match = re.fullmatch(pattern, path)
            if match:
                resource, resource_id = name, int(match.group(1))
                break
        if path == "/project":
            resource, resource_id = "projects", 1
        elif path == "/task" and params and "boardId" in params:
            resource, resource_id = "tasks", int(params["boardId"])
        elif path == "/task-priority":
            resource, resource_id = "priorities", 1
        if resource is None or resource_id is None or resource_id < 1:
            raise PHPClientError(f"Unsupported analytics service read: {path}")

        self._get_client().headers["X-Analytics-Service-Key"] = self._service_key
        return await super()._request(
            "GET",
            "/analytics/internal-data",
            params={"resource": resource, "id": resource_id},
        )


def create_background_php_client(base_url: str, *, verify_ssl: bool) -> PHPClient:
    """Use service credentials only in trusted jobs when explicitly configured."""
    key = os.getenv("ANALYTICS_SERVICE_KEY", "").strip()
    if key:
        return ServicePHPClient(base_url, service_key=key, verify_ssl=verify_ssl)
    return PHPClient(base_url, verify_ssl=verify_ssl)
