import httpx
import jwt
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.api.dependencies import CurrentUser, get_current_user, require_admin
from app.infrastructure.php_client import PHPClient, PHPNotFoundError, PHPTimeoutError

TEST_SECRET = "test-jwt-secret"


@pytest.mark.asyncio
async def test_php_client_fetches_metadata():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/projects/10":
            return httpx.Response(200, json={"id": 10, "name": "TaskFlow"})
        if request.url.path == "/api/v1/projects/10/columns":
            return httpx.Response(
                200,
                json=[
                    {"id": 1, "name": "Todo", "is_final": False},
                    {"id": 2, "name": "Done", "is_final": True},
                ],
            )
        if request.url.path == "/api/v1/projects/10/tasks":
            return httpx.Response(
                200,
                json=[{"id": 100, "story_points": 5, "difficulty": "hard"}],
            )
        return httpx.Response(404)

    client = PHPClient(
        base_url="http://php-test",
        transport=httpx.MockTransport(handler),
    )
    try:
        project = await client.get_project(10, token="abc")
        columns = await client.get_project_columns(10, token="abc")
        tasks = await client.get_project_tasks_metadata(10, token="abc")

        assert project["name"] == "TaskFlow"
        assert any(col["is_final"] is True for col in columns)
        assert tasks[0]["story_points"] == 5
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_php_client_handles_404():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "Not found"})

    client = PHPClient(
        base_url="http://php-test",
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(PHPNotFoundError):
            await client.get_project(999)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_php_client_retries_and_raises_timeout():
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ReadTimeout("Timed out")

    client = PHPClient(
        base_url="http://php-test",
        max_retries=2,
        retry_backoff=0.01,
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(PHPTimeoutError):
            await client.get_project(1)
        assert attempts == 2
    finally:
        await client.close()


def test_auth_dependencies_401_403_and_200(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", TEST_SECRET)
    monkeypatch.setenv("JWT_ALGORITHM", "HS256")

    app = FastAPI()

    @app.get("/protected")
    async def protected(user: CurrentUser = Depends(get_current_user)):
        return {"user_id": user.user_id, "role": user.role}

    @app.post("/admin/rebuild")
    async def rebuild(user: CurrentUser = Depends(require_admin)):
        return {"status": "ok", "admin_id": user.user_id}

    test_client = TestClient(app)

    assert test_client.get("/protected").status_code == 401

    assert (
        test_client.get(
            "/protected", headers={"Authorization": "Bearer invalid.token.here"}
        ).status_code
        == 401
    )

    user_token = jwt.encode({"sub": "42", "role": "user"}, TEST_SECRET, algorithm="HS256")
    assert (
        test_client.get(
            "/protected", headers={"Authorization": f"Bearer {user_token}"}
        ).status_code
        == 200
    )
    assert (
        test_client.post(
            "/admin/rebuild", headers={"Authorization": f"Bearer {user_token}"}
        ).status_code
        == 403
    )

    admin_token = jwt.encode({"sub": "1", "role": "admin"}, TEST_SECRET, algorithm="HS256")
    resp = test_client.post(
        "/admin/rebuild", headers={"Authorization": f"Bearer {admin_token}"}
    )
    assert resp.status_code == 200
    assert resp.json()["admin_id"] == "1"