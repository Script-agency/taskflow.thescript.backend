import datetime as dt
from unittest.mock import AsyncMock

import httpx
import pytest

from app.api.routers import projects
from app.calculators.summary import SummaryCalculator
from app.infrastructure.php_client import PHPClientError, resolve_php_token
from app.infrastructure.service_php_client import ServicePHPClient
from app.orchestration.event_processor import _resolve_final_columns_for_payload
from app.schemas import PeriodParams


@pytest.mark.asyncio
async def test_service_client_only_uses_restricted_read_endpoint() -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"items": [{"id": 41, "isFinal": True}]})

    client = ServicePHPClient("https://php.example", service_key="a" * 32)
    client._transport = httpx.MockTransport(respond)
    try:
        assert await client.get_board_columns(12, token="user-token") == [
            {"id": 41, "isFinal": True}
        ]
        assert requests[0].url.path == "/analytics/internal-data"
        assert requests[0].url.params["resource"] == "columns"
        assert requests[0].url.params["id"] == "12"
        assert requests[0].headers["X-Analytics-Service-Key"] == "a" * 32
        assert "Authorization" not in requests[0].headers
        with pytest.raises(PHPClientError):
            await client.get_user(5)
        with pytest.raises(PHPClientError):
            await client._request("POST", "/project/1")
    finally:
        await client.close()


def test_service_key_must_be_configured_securely() -> None:
    with pytest.raises(ValueError):
        ServicePHPClient("https://php.example", service_key="short")


@pytest.mark.asyncio
async def test_final_columns_forward_worker_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PHP_API_TOKEN", "worker-token")
    client = AsyncMock()
    client.get_board_columns.return_value = [{"id": 7, "isFinal": True}]
    client.get_project_columns.return_value = [{"id": 8, "isFinal": True}]
    assert await _resolve_final_columns_for_payload(client, {"board_id": 2}) == {7}
    client.get_board_columns.assert_awaited_once_with(2, token="worker-token")
    assert await _resolve_final_columns_for_payload(
        client, {"project_id": 3, "token": "request-token"}
    ) == {8}
    client.get_project_columns.assert_awaited_once_with(3, token="request-token")
    assert resolve_php_token({"token": "  "}) == "worker-token"


@pytest.mark.asyncio
async def test_summary_forwards_credentials_for_final_columns() -> None:
    client = AsyncMock()
    client.get_board_columns.return_value = [{"id": 13, "isFinal": True}]
    client.get_project_columns.return_value = [{"id": 14, "isFinal": True}]
    calculator = SummaryCalculator.__new__(SummaryCalculator)
    calculator._php_client = client
    assert await calculator._fetch_final_column_ids_from_php(
        board_id=2, project_id=None, token="job-token"
    ) == {13}
    assert await calculator._fetch_final_column_ids_from_php(
        board_id=None, project_id=3, token="other-token"
    ) == {14}
    client.get_board_columns.assert_awaited_once_with(2, token="job-token")
    client.get_project_columns.assert_awaited_once_with(3, token="other-token")


@pytest.mark.asyncio
async def test_project_ktu_uses_calendar_month(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(projects, "get_current_analytics_date", lambda: dt.date(2026, 12, 17))
    fetch = AsyncMock(return_value=[])
    monkeypatch.setattr(projects, "fetch_project_ktu", fetch)
    await projects.get_project_ktu(13, _user=None, period=PeriodParams())  # type: ignore[arg-type]
    fetch.assert_awaited_once_with(13, dt.date(2026, 12, 1), dt.date(2026, 12, 31))
