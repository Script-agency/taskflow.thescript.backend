from datetime import date

import jwt
from fastapi.testclient import TestClient

from app.api.routers import boards, projects
from app.main import app
from app.schemas import (
    BoardSummaryItem,
    DwellTimeItem,
    ProjectKtuItem,
    ProjectSummaryItem,
    format_dwell_human,
)

TEST_SECRET = "test-jwt-secret-key-at-least-32-bytes"


def _auth_headers(monkeypatch) -> dict[str, str]:
    monkeypatch.setenv("JWT_SECRET", TEST_SECRET)
    monkeypatch.setenv("JWT_ALGORITHM", "HS256")
    token = jwt.encode({"sub": "10", "role": "user"}, TEST_SECRET, algorithm="HS256")
    return {"Authorization": f"Bearer {token}"}


def test_project_and_board_dwell_time_format_b2(monkeypatch):
    headers = _auth_headers(monkeypatch)

    mock_items = [
        DwellTimeItem(
            columnId=10,
            columnName="To Do",
            avgDwellSeconds=86400,
            avgDwellHuman=format_dwell_human(86400),
            taskCount=45,
        ),
        DwellTimeItem(
            columnId=11,
            columnName="In Progress",
            avgDwellSeconds=172800,
            avgDwellHuman=format_dwell_human(172800),
            taskCount=30,
        ),
        DwellTimeItem(
            columnId=12,
            columnName="Done",
            avgDwellSeconds=None,
            avgDwellHuman=format_dwell_human(None, is_final=True),
            taskCount=120,
        ),
    ]

    async def fake_project_dwell(_project_id, _start, _end):
        return mock_items

    async def fake_board_dwell(_board_id, _start, _end):
        return mock_items

    monkeypatch.setattr(projects, "fetch_project_dwell_time", fake_project_dwell)
    monkeypatch.setattr(boards, "fetch_board_dwell_time", fake_board_dwell)

    client = TestClient(app)

    for url in ("/api/analytics/projects/1/dwell-time", "/api/analytics/boards/5/dwell-time"):
        resp = client.get(url, headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data == {
            "items": [
                {
                    "columnId": 10,
                    "columnName": "To Do",
                    "avgDwellSeconds": 86400,
                    "avgDwellHuman": "1 day",
                    "taskCount": 45,
                },
                {
                    "columnId": 11,
                    "columnName": "In Progress",
                    "avgDwellSeconds": 172800,
                    "avgDwellHuman": "2 days",
                    "taskCount": 30,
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


def test_project_summary_ktu_and_board_summary(monkeypatch):
    headers = _auth_headers(monkeypatch)

    async def fake_project_summary(project_id, start, end):
        return ProjectSummaryItem(
            projectId=project_id,
            totalTasks=10,
            activeTasks=4,
            completedTasks=6,
            conversionRate=60.0,
            avgTaskLifetimeSeconds=86400,
            totalActions=25,
            actionsByType={"task.created": 10, "task.moved": 15},
            periodStart=start,
            periodEnd=end,
        )

    async def fake_project_ktu(project_id, _start, _end):
        return [
            ProjectKtuItem(
                userId=1,
                projectId=project_id,
                userSpSum=15.0,
                totalSpSum=30.0,
                ktuValue=50.0,
                periodStart=date(2026, 11, 1),
                periodEnd=date(2026, 11, 30),
            )
        ]

    async def fake_board_summary(board_id, start, end):
        return BoardSummaryItem(
            boardId=board_id,
            totalTasks=5,
            activeTasks=2,
            completedTasks=3,
            conversionRate=60.0,
            avgTaskLifetimeSeconds=43200,
            totalActions=12,
            actionsByType={"task.created": 5, "task.moved": 7},
            periodStart=start,
            periodEnd=end,
        )

    monkeypatch.setattr(projects, "fetch_project_summary", fake_project_summary)
    monkeypatch.setattr(projects, "fetch_project_ktu", fake_project_ktu)
    monkeypatch.setattr(boards, "fetch_board_summary", fake_board_summary)

    client = TestClient(app)

    resp_ps = client.get(
        "/api/analytics/projects/1/summary?periodStart=2026-11-01&periodEnd=2026-11-30",
        headers=headers,
    )
    assert resp_ps.status_code == 200
    assert resp_ps.json()["item"]["projectId"] == 1
    assert resp_ps.json()["item"]["conversionRate"] == 60.0

    resp_ktu = client.get("/api/analytics/projects/1/ktu", headers=headers)
    assert resp_ktu.status_code == 200
    assert resp_ktu.json()["items"][0]["ktuValue"] == 50.0

    resp_bs = client.get("/api/analytics/boards/7/summary", headers=headers)
    assert resp_bs.status_code == 200
    assert resp_bs.json()["item"]["boardId"] == 7


def test_validation_and_unauthorized(monkeypatch):
    headers = _auth_headers(monkeypatch)
    client = TestClient(app)

    assert client.get("/api/analytics/projects/1/summary").status_code == 401
    assert (
        client.get(
            "/api/analytics/projects/1/dwell-time?periodStart=2026-11-30&periodEnd=2026-11-01",
            headers=headers,
        ).status_code
        == 400
    )