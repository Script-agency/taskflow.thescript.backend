import calendar
from datetime import UTC, date, datetime, timedelta

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from app.api.dependencies import get_php_client
from app.api.routers import boards, projects
from app.infrastructure.php_client import PHPClient
from app.main import app
from app.schemas import (
    BoardSummaryItem,
    DwellTimeItem,
    ProjectKtuItem,
    ProjectSummaryItem,
    format_dwell_human,
)


def _setup_jwt_keys(monkeypatch) -> str:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    pub_pem = (
        private_key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("utf-8")
    )

    monkeypatch.setenv("JWT_ALGORITHM", "RS256")
    monkeypatch.setenv("JWT_PUBLIC_KEY", pub_pem)
    monkeypatch.setenv("OAUTH2_CLIENT_ID", "taskflow")
    return priv_pem


def _make_headers(priv_pem: str, sub: str) -> dict[str, str]:
    token = jwt.encode(
        {
            "sub": sub,
            "aud": "taskflow",
            "client_id": "taskflow",
            "exp": datetime.now(UTC) + timedelta(minutes=15),
        },
        priv_pem,
        algorithm="RS256",
    )
    return {"Authorization": f"Bearer {token}"}


def _install_php_mock() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users":
            pid = request.url.params.get("passportId")
            if pid == "501":
                return httpx.Response(200, json={"items": [{"id": 10, "passport_id": 501}]})
            if pid == "502":
                return httpx.Response(200, json={"items": [{"id": 99, "passport_id": 502}]})
            return httpx.Response(200, json={"items": []})
        if request.url.path == "/project/1":
            return httpx.Response(200, json={"item": {"id": 1, "name": "Alpha"}})
        if request.url.path == "/project/1/member":
            return httpx.Response(200, json={"items": [{"userId": 10}]})
        if request.url.path == "/project/1/board":
            return httpx.Response(200, json={"items": [{"id": 5, "projectId": 1}]})
        if request.url.path == "/board/5":
            return httpx.Response(200, json={"item": {"id": 5, "projectId": 1}})
        if request.url.path == "/board/5/column":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": 10, "name": "To Do", "isFinal": False},
                        {"id": 11, "name": "In Progress", "isFinal": False},
                        {"id": 12, "name": "Done", "isFinal": True},
                    ]
                },
            )
        return httpx.Response(404, json={"error": "Not found"})

    async def override_client():
        c = PHPClient(base_url="http://webserver", transport=httpx.MockTransport(handler))
        await c.connect()
        try:
            yield c
        finally:
            await c.close()

    app.dependency_overrides[get_php_client] = override_client


def test_project_and_board_dwell_time_with_real_columns(monkeypatch):
    priv_pem = _setup_jwt_keys(monkeypatch)
    headers = _make_headers(priv_pem, sub="501")
    _install_php_mock()

    async def fake_project_dwell(_project_id, _start, _end, columns_meta):
        assert [c["name"] for c in columns_meta] == ["To Do", "In Progress", "Done"]
        return [
            DwellTimeItem(
                columnId=10,
                columnName="To Do",
                avgDwellSeconds=86400,
                avgDwellHuman=format_dwell_human(86400),
                taskCount=45,
            ),
            DwellTimeItem(
                columnId=12,
                columnName="Done",
                avgDwellSeconds=None,
                avgDwellHuman=format_dwell_human(None, is_final=True),
                taskCount=120,
            ),
        ]

    async def fake_board_dwell(_board_id, _start, _end, columns_meta):
        return await fake_project_dwell(1, _start, _end, columns_meta)

    monkeypatch.setattr(projects, "fetch_project_dwell_time", fake_project_dwell)
    monkeypatch.setattr(boards, "fetch_board_dwell_time", fake_board_dwell)

    client = TestClient(app)
    try:
        for url in ("/api/analytics/projects/1/dwell-time", "/api/analytics/boards/5/dwell-time"):
            resp = client.get(url, headers=headers)
            assert resp.status_code == 200
            assert resp.json() == {
                "items": [
                    {
                        "columnId": 10,
                        "columnName": "To Do",
                        "avgDwellSeconds": 86400,
                        "avgDwellHuman": "1 day",
                        "taskCount": 45,
                    },
                    {
                        "columnId": 12,
                        "columnName": "Done",
                        "avgDwellSeconds": None,
                        "avgDwellHuman": "final",
                        "taskCount": 120,
                    },
                ]
            }
    finally:
        app.dependency_overrides.clear()


def test_all_five_routes_with_passport_sub_different_from_local_user_id(monkeypatch):
    priv_pem = _setup_jwt_keys(monkeypatch)
    member_headers = _make_headers(priv_pem, sub="501")
    stranger_headers = _make_headers(priv_pem, sub="502")
    _install_php_mock()

    captured_period: list[tuple[date, date]] = []

    async def fake_project_dwell(_project_id, _start, _end, _columns_meta):
        return [
            DwellTimeItem(
                columnId=10,
                columnName="To Do",
                avgDwellSeconds=3600,
                avgDwellHuman=format_dwell_human(3600),
                taskCount=5,
            )
        ]

    async def fake_board_dwell(_board_id, _start, _end, _columns_meta):
        return await fake_project_dwell(1, _start, _end, _columns_meta)

    async def fake_project_ktu(project_id, start, end):
        captured_period.append((start, end))
        return [
            ProjectKtuItem(
                userId=10,
                projectId=project_id,
                userSpSum=15.0,
                totalSpSum=30.0,
                ktuValue=50.0,
                periodStart=start,
                periodEnd=end,
            )
        ]

    async def fake_project_summary(project_id, start, end):
        return ProjectSummaryItem(
            projectId=project_id,
            totalTasks=1,
            activeTasks=1,
            completedTasks=0,
            conversionRate=0.0,
            avgTaskLifetimeSeconds=None,
            totalActions=1,
            actionsByType={"task.created": 1},
            periodStart=start,
            periodEnd=end,
        )

    async def fake_board_summary(board_id, start, end):
        return BoardSummaryItem(
            boardId=board_id,
            totalTasks=1,
            activeTasks=1,
            completedTasks=0,
            conversionRate=0.0,
            avgTaskLifetimeSeconds=None,
            totalActions=1,
            actionsByType={"task.created": 1},
            periodStart=start,
            periodEnd=end,
        )

    monkeypatch.setattr(projects, "fetch_project_dwell_time", fake_project_dwell)
    monkeypatch.setattr(boards, "fetch_board_dwell_time", fake_board_dwell)
    monkeypatch.setattr(projects, "fetch_project_ktu", fake_project_ktu)
    monkeypatch.setattr(projects, "fetch_project_summary", fake_project_summary)
    monkeypatch.setattr(boards, "fetch_board_summary", fake_board_summary)

    client = TestClient(app)
    five_routes = (
        "/api/analytics/projects/1/dwell-time",
        "/api/analytics/projects/1/ktu",
        "/api/analytics/projects/1/summary",
        "/api/analytics/boards/5/dwell-time",
        "/api/analytics/boards/5/summary",
    )

    try:
        # Passport sub=501 -> local users.id=10 (project member): all 5 routes return 200
        for url in five_routes:
            resp = client.get(url, headers=member_headers)
            assert resp.status_code == 200, f"Expected 200 for {url}, got {resp.status_code}"

        today = date.today()
        last_day = calendar.monthrange(today.year, today.month)[1]
        assert captured_period == [(today.replace(day=1), today.replace(day=last_day))]

        # Passport sub=502 -> local users.id=99 (non-member): all 5 routes return 403
        for url in five_routes:
            resp = client.get(url, headers=stranger_headers)
            assert resp.status_code == 403, f"Expected 403 for {url}, got {resp.status_code}"

        # Nonexistent project -> 404
        resp_404 = client.get("/api/analytics/projects/9999/summary", headers=member_headers)
        assert resp_404.status_code == 404
    finally:
        app.dependency_overrides.clear()
