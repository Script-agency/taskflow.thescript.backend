from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.api.dependencies import (
    CurrentUser,
    get_current_user,
    get_php_client,
    require_admin,
    verify_board_access,
    verify_project_access,
)
from app.infrastructure.php_client import PHPClient, PHPNotFoundError


def _generate_rsa_pair() -> tuple[str, str]:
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
    return priv_pem, pub_pem


@pytest.mark.asyncio
async def test_php_client_yii_routes():
    visited_paths: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        visited_paths.append(request.url.path)
        if request.url.path == "/project/10":
            return httpx.Response(200, json={"item": {"id": 10, "name": "Alpha"}})
        if request.url.path == "/project/10/member":
            return httpx.Response(200, json={"items": [{"userId": 1, "role": "owner"}]})
        if request.url.path == "/project/10/board":
            return httpx.Response(200, json={"items": [{"id": 5, "projectId": 10}]})
        if request.url.path == "/board/5/column":
            return httpx.Response(
                200,
                json={"items": [{"id": 12, "name": "Done", "isFinal": True}]},
            )
        if request.url.path == "/company/3/member":
            return httpx.Response(200, json={"items": [{"userId": 1, "role": "admin"}]})
        if request.url.path == "/users" and request.url.params.get("passportId") == "501":
            return httpx.Response(
                200,
                json={"items": [{"id": 10, "passport_id": 501, "email": "u@example.com"}]},
            )
        if request.url.path == "/roles/77":
            return httpx.Response(
                200,
                json={"item": {"id": 77, "name": "admin", "description": "Admin role"}},
            )
        return httpx.Response(404, json={"error": "Not found"})

    client = PHPClient(
        base_url="https://webserver",
        retry_backoff=0.01,
        verify_ssl=False,
        transport=httpx.MockTransport(handler),
    )

    project = await client.get_project(10)
    assert project["name"] == "Alpha"

    members = await client.get_project_members(10)
    assert len(members) == 1

    cols = await client.get_project_columns(10)
    assert cols == [{"id": 12, "name": "Done", "isFinal": True}]

    comp_members = await client.get_company_members(3)
    assert comp_members[0]["role"] == "admin"

    local_user = await client.get_user_by_passport_id(501)
    assert local_user is not None
    assert local_user["id"] == 10

    role = await client.get_role(77)
    assert role["name"] == "admin"

    assert visited_paths == [
        "/project/10",
        "/project/10/member",
        "/project/10/board",
        "/board/5/column",
        "/company/3/member",
        "/users",
        "/roles/77",
    ]

    with pytest.raises(PHPNotFoundError):
        await client.get_project(999)

    await client.close()


@pytest.mark.asyncio
async def test_get_project_tasks_metadata_fetches_boards_priorities_and_stickers():
    requests_log: list[tuple[str, dict[str, str]]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests_log.append((request.url.path, dict(request.url.params)))
        if request.url.path == "/project/10/board":
            return httpx.Response(
                200,
                json={"items": [{"id": 5, "projectId": 10}, {"id": 6, "projectId": 10}]},
            )
        if request.url.path == "/task-priority":
            return httpx.Response(
                200,
                json={"items": [{"id": 2, "value": 1, "label": "High", "color": "#ff9900"}]},
            )
        if request.url.path == "/task" and request.url.params.get("boardId") == "5":
            return httpx.Response(
                200,
                json={"items": [{"id": 101, "boardId": 5, "priorityId": 2, "title": "Task A"}]},
            )
        if request.url.path == "/task" and request.url.params.get("boardId") == "6":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": 102, "boardId": 6, "priorityId": 2, "title": "Task B"},
                        {"id": 103, "boardId": 6, "priorityId": 2, "title": "Task C"},
                    ]
                },
            )
        if request.url.path == "/task/101/sticker":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": 1, "name": "SP", "type": "system", "data": {"value": 5}},
                        {"id": 2, "name": "complexity", "type": "user", "data": {"value": 4}},
                    ]
                },
            )
        if request.url.path == "/task/102/sticker":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": 3, "name": "difficulty", "type": "user", "data": {"value": 3}},
                    ]
                },
            )
        if request.url.path == "/task/103/sticker":
            return httpx.Response(
                200,
                json={"items": [{"id": 4, "name": "Bug", "type": "system", "data": {"time": 30}}]},
            )
        return httpx.Response(404, json={"error": "Not found"})

    client = PHPClient(
        base_url="https://webserver",
        retry_backoff=0.01,
        verify_ssl=False,
        transport=httpx.MockTransport(handler),
    )

    tasks = await client.get_project_tasks_metadata(10)
    await client.close()

    assert [t["id"] for t in tasks] == [101, 102, 103]

    assert tasks[0]["projectId"] == 10
    assert tasks[0]["priorityValue"] == 1
    assert tasks[0]["priorityLabel"] == "High"
    assert tasks[0]["stickers"] == [
        {"id": 1, "name": "SP", "type": "system", "data": {"value": 5}},
        {"id": 2, "name": "complexity", "type": "user", "data": {"value": 4}},
    ]
    assert "storyPoints" not in tasks[0]

    assert tasks[1]["stickers"] == [
        {"id": 3, "name": "difficulty", "type": "user", "data": {"value": 3}},
    ]

    assert tasks[2]["stickers"] == [
        {"id": 4, "name": "Bug", "type": "system", "data": {"time": 30}},
    ]

    assert ("/task", {"boardId": "5"}) in requests_log
    assert ("/task", {"boardId": "6"}) in requests_log
    assert ("/task/101/sticker", {}) in requests_log
    assert ("/task/102/sticker", {}) in requests_log
    assert ("/task/103/sticker", {}) in requests_log
    assert all("projectId" not in params for path, params in requests_log if path == "/task")


@pytest.mark.asyncio
async def test_get_project_tasks_metadata_propagates_404_on_stickers():
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/project/10/board":
            return httpx.Response(200, json={"items": [{"id": 5, "projectId": 10}]})
        if request.url.path == "/task-priority":
            return httpx.Response(200, json={"items": []})
        if request.url.path == "/task" and request.url.params.get("boardId") == "5":
            return httpx.Response(
                200,
                json={"items": [{"id": 101, "boardId": 5, "title": "Task A"}]},
            )
        if request.url.path == "/task/101/sticker":
            return httpx.Response(404, json={"error": "Task not found"})
        return httpx.Response(404, json={"error": "Not found"})

    client = PHPClient(
        base_url="https://webserver",
        retry_backoff=0.01,
        verify_ssl=False,
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(PHPNotFoundError):
            await client.get_project_tasks_metadata(10)
    finally:
        await client.close()


def test_rs256_jwt_aud_and_project_permissions(monkeypatch):
    priv_pem, pub_pem = _generate_rsa_pair()
    monkeypatch.setenv("JWT_ALGORITHM", "RS256")
    monkeypatch.setenv("JWT_PUBLIC_KEY", pub_pem)
    monkeypatch.setenv("OAUTH2_CLIENT_ID", "taskflow")

    test_app = FastAPI()

    @test_app.get("/me")
    async def me(user: CurrentUser = Depends(get_current_user)):
        return {
            "user_id": user.user_id,
            "passport_id": user.passport_id,
            "is_admin": user.is_admin,
        }

    @test_app.get("/admin")
    async def admin_only(user: CurrentUser = Depends(require_admin)):
        return {"ok": True}

    @test_app.get("/projects/{projectId}/check")
    async def project_check(
        projectId: int,
        user: CurrentUser = Depends(verify_project_access),
    ):
        return {"project_id": projectId, "user_id": user.user_id}

    @test_app.get("/boards/{boardId}/check")
    async def board_check(
        boardId: int,
        user: CurrentUser = Depends(verify_board_access),
    ):
        return {"board_id": boardId, "user_id": user.user_id}

    async def fake_php_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users":
            pid = request.url.params.get("passportId")
            if pid == "501":
                return httpx.Response(200, json={"items": [{"id": 10, "passport_id": 501}]})
            if pid == "502":
                return httpx.Response(200, json={"items": [{"id": 99, "passport_id": 502}]})
            if pid == "998":
                return httpx.Response(404, json={"error": "Not found"})
            if pid == "503":
                return httpx.Response(500, json={"error": "PHP internal error"})
            return httpx.Response(200, json={"items": []})
        if request.url.path == "/project/10":
            return httpx.Response(200, json={"item": {"id": 10}})
        if request.url.path == "/project/10/member":
            return httpx.Response(200, json={"items": [{"userId": 10}]})
        if request.url.path == "/board/5":
            return httpx.Response(200, json={"item": {"id": 5, "projectId": 10}})
        return httpx.Response(404)

    async def override_php_client():
        c = PHPClient(
            base_url="https://webserver",
            retry_backoff=0.01,
            verify_ssl=False,
            transport=httpx.MockTransport(fake_php_handler),
        )
        await c.connect()
        try:
            yield c
        finally:
            await c.close()

    test_app.dependency_overrides[get_php_client] = override_php_client
    client = TestClient(test_app)

    now = datetime.now(UTC)

    # 1. Token without aud -> 401
    token_no_aud = jwt.encode(
        {"sub": "501", "exp": now + timedelta(minutes=10)},
        priv_pem,
        algorithm="RS256",
    )
    assert client.get("/me", headers={"Authorization": f"Bearer {token_no_aud}"}).status_code == 401

    # 2. Token with wrong client_id -> 401
    token_wrong_client = jwt.encode(
        {
            "sub": "501",
            "aud": "taskflow",
            "client_id": "other",
            "exp": now + timedelta(minutes=10),
        },
        priv_pem,
        algorithm="RS256",
    )
    assert (
        client.get("/me", headers={"Authorization": f"Bearer {token_wrong_client}"}).status_code
        == 401
    )

    # 3. Valid RS256 token where Passport sub (501) != local users.id (10) -> 200
    token_member = jwt.encode(
        {
            "sub": "501",
            "aud": "taskflow",
            "client_id": "taskflow",
            "exp": now + timedelta(minutes=10),
        },
        priv_pem,
        algorithm="RS256",
    )
    me_resp = client.get("/me", headers={"Authorization": f"Bearer {token_member}"})
    assert me_resp.status_code == 200
    assert me_resp.json()["user_id"] == 10
    assert me_resp.json()["passport_id"] == "501"

    assert (
        client.get(
            "/projects/10/check",
            headers={"Authorization": f"Bearer {token_member}"},
        ).status_code
        == 200
    )
    assert (
        client.get(
            "/boards/5/check",
            headers={"Authorization": f"Bearer {token_member}"},
        ).status_code
        == 200
    )

    # 4. Valid RS256 token mapped to non-member local user (sub=502 -> users.id=99) -> 403
    token_stranger = jwt.encode(
        {
            "sub": "502",
            "aud": "taskflow",
            "client_id": "taskflow",
            "exp": now + timedelta(minutes=10),
        },
        priv_pem,
        algorithm="RS256",
    )
    assert (
        client.get(
            "/projects/10/check",
            headers={"Authorization": f"Bearer {token_stranger}"},
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/boards/5/check",
            headers={"Authorization": f"Bearer {token_stranger}"},
        ).status_code
        == 403
    )

    # 5. Expired RS256 token -> 401
    token_expired = jwt.encode(
        {
            "sub": "501",
            "aud": "taskflow",
            "client_id": "taskflow",
            "exp": now - timedelta(minutes=1),
        },
        priv_pem,
        algorithm="RS256",
    )
    resp_expired = client.get("/me", headers={"Authorization": f"Bearer {token_expired}"})
    assert resp_expired.status_code == 401

    # 6. Valid RS256 token whose sub is absent in local users table -> 404
    token_unknown_user = jwt.encode(
        {
            "sub": "999",
            "aud": "taskflow",
            "client_id": "taskflow",
            "exp": now + timedelta(minutes=10),
        },
        priv_pem,
        algorithm="RS256",
    )
    resp_unknown = client.get("/me", headers={"Authorization": f"Bearer {token_unknown_user}"})
    assert resp_unknown.status_code == 404

    # 7. Valid RS256 token when PHP /users returns 404 -> 404
    token_php_404_user = jwt.encode(
        {
            "sub": "998",
            "aud": "taskflow",
            "client_id": "taskflow",
            "exp": now + timedelta(minutes=10),
        },
        priv_pem,
        algorithm="RS256",
    )
    resp_php_404 = client.get("/me", headers={"Authorization": f"Bearer {token_php_404_user}"})
    assert resp_php_404.status_code == 404

    # 8. Valid RS256 token when PHP backend is unavailable -> 503
    token_php_down = jwt.encode(
        {
            "sub": "503",
            "aud": "taskflow",
            "client_id": "taskflow",
            "exp": now + timedelta(minutes=10),
        },
        priv_pem,
        algorithm="RS256",
    )
    resp_php_503 = client.get("/me", headers={"Authorization": f"Bearer {token_php_down}"})
    assert resp_php_503.status_code == 503


def test_require_admin_resolves_system_role_via_php_api(monkeypatch):
    priv_pem, pub_pem = _generate_rsa_pair()
    monkeypatch.setenv("JWT_ALGORITHM", "RS256")
    monkeypatch.setenv("JWT_PUBLIC_KEY", pub_pem)
    monkeypatch.setenv("OAUTH2_CLIENT_ID", "taskflow")

    test_app = FastAPI()

    @test_app.get("/me")
    async def me(user: CurrentUser = Depends(get_current_user)):
        return {"user_id": user.user_id, "role": user.role, "is_admin": user.is_admin}

    @test_app.get("/admin")
    async def admin_only(user: CurrentUser = Depends(require_admin)):
        return {"ok": True, "user_id": user.user_id}

    async def fake_php_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users":
            pid = request.url.params.get("passportId")
            if pid == "601":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": 10,
                                "passport_id": 601,
                                "roles": [
                                    {
                                        "id": 1,
                                        "user_id": 10,
                                        "role_id": 77,
                                        "assigned_at": "2026-01-01 00:00:00",
                                        "assigned_by": None,
                                    }
                                ],
                            }
                        ]
                    },
                )
            if pid == "602":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": 11,
                                "passport_id": 602,
                                "roles": [
                                    {
                                        "id": 2,
                                        "user_id": 11,
                                        "role_id": 1,
                                        "assigned_at": "2026-01-01 00:00:00",
                                        "assigned_by": None,
                                    }
                                ],
                            }
                        ]
                    },
                )
            return httpx.Response(200, json={"items": []})
        if request.url.path == "/roles/77":
            return httpx.Response(
                200,
                json={
                    "item": {
                        "id": 77,
                        "name": "admin",
                        "description": "System administrator",
                        "created_at": "2026-01-01 00:00:00",
                    }
                },
            )
        if request.url.path == "/roles/1":
            return httpx.Response(
                200,
                json={
                    "item": {
                        "id": 1,
                        "name": "user",
                        "description": "Regular user",
                        "created_at": "2026-01-01 00:00:00",
                    }
                },
            )
        return httpx.Response(404)

    async def override_php_client():
        c = PHPClient(
            base_url="https://webserver",
            retry_backoff=0.01,
            verify_ssl=False,
            transport=httpx.MockTransport(fake_php_handler),
        )
        await c.connect()
        try:
            yield c
        finally:
            await c.close()

    test_app.dependency_overrides[get_php_client] = override_php_client
    client = TestClient(test_app)
    now = datetime.now(UTC)

    # 1. System admin resolved via GET /roles/{role_id} without admin claims in JWT -> 200
    admin_token = jwt.encode(
        {
            "sub": "601",
            "aud": "taskflow",
            "client_id": "taskflow",
            "exp": now + timedelta(minutes=10),
        },
        priv_pem,
        algorithm="RS256",
    )
    me_admin = client.get("/me", headers={"Authorization": f"Bearer {admin_token}"})
    assert me_admin.status_code == 200
    assert me_admin.json() == {"user_id": 10, "role": "admin", "is_admin": True}
    assert (
        client.get("/admin", headers={"Authorization": f"Bearer {admin_token}"}).status_code == 200
    )

    # 2. Regular user resolved via GET /roles/{role_id} -> 403 on require_admin
    user_token = jwt.encode(
        {
            "sub": "602",
            "aud": "taskflow",
            "client_id": "taskflow",
            "exp": now + timedelta(minutes=10),
        },
        priv_pem,
        algorithm="RS256",
    )
    me_user = client.get("/me", headers={"Authorization": f"Bearer {user_token}"})
    assert me_user.status_code == 200
    assert me_user.json() == {"user_id": 11, "role": "user", "is_admin": False}
    assert (
        client.get("/admin", headers={"Authorization": f"Bearer {user_token}"}).status_code == 403
    )
