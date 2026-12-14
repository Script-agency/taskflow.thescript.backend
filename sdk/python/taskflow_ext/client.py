import requests
from typing import Any, Dict, Optional

from .exceptions import APIError, ConnectionError

class TaskflowClient:
    def __init__(
        self,
        base_url: str,
        extension_token: str,
        timeout: int = 10,
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()

        self.session.headers.update({
            "X-Extension-Token": extension_token,
            "Content-Type": "application/json",
        })

    def request(
        self,
        method: str,
        path: str,
        data: Optional[Dict[str, Any]] = None,
        authorization: Optional[str] = None,
    ) -> Any:
        headers = {}

        if authorization:
            headers["Authorization"] = authorization

        url = f"{self.base_url}/{path.lstrip('/')}"

        try:
            response = self.session.request(
                method=method,
                url=url,
                json=data,
                headers=headers,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise ConnectionError(str(exc)) from exc

        if response.status_code == 401:
            raise APIError("Invalid extension token", 401)

        if not response.ok:
            raise APIError(
                response.text or "TASKFLOW API error",
                response.status_code,
            )

        if not response.content:
            return None

        try:
            return response.json()
        except ValueError:
            return response.text

    def get(self, path: str, authorization: Optional[str] = None):
        return self.request("GET", path, authorization=authorization)

    def post(
        self,
        path: str,
        data: Optional[Dict[str, Any]] = None,
        authorization: Optional[str] = None,
    ):
        return self.request(
            "POST",
            path,
            data=data,
            authorization=authorization,
        )