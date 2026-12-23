import os
from typing import Any

import requests

from .exceptions import ApiError


class CoreClient:
    def __init__(self, base_url: str | None = None, token: str | None = None, timeout: float = 5.0):
        self.base_url = (base_url or os.environ.get("CORE_API_URL", "http://webserver")).rstrip("/")
        self.token = token or os.environ.get("EXTENSION_TOKEN", "")
        self.timeout = timeout

    def request(self, method: str, path: str, authorization: str | None = None, **kwargs: Any) -> Any:
        headers = {"X-Extension-Token": self.token}
        if authorization:
            headers["Authorization"] = authorization
        response = requests.request(
            method, f"{self.base_url}/{path.lstrip('/')}", headers=headers, timeout=self.timeout, **kwargs
        )
        if not response.ok:
            raise ApiError(response.status_code, response.text)
        return response.json() if response.content else None
