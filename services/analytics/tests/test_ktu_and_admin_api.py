from __future__ import annotations

import asyncio
import calendar
import datetime as dt
import fnmatch
import logging
from collections.abc import AsyncIterator, MutableMapping
from decimal import Decimal
from typing import Any, cast
from unittest.mock import AsyncMock

import httpx
import jwt
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import delete, or_, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.api.dependencies import get_php_client
from app.api.routers import admin, ktu
from app.infrastructure.db import (
    ActionLogModel,
    AnalyticsSummaryModel,
    KtuRecordModel,
    TaskDwellTimeModel,
    UserTaskLoadModel,
    async_session_factory,
    engine,
    get_db_session,
)
from app.infrastructure.php_client import PHPClient, PHPClientError, PHPNotFoundError
from app.infrastructure.redis_client import RedisClient
from app.main import app
from app.orchestration.rebuild_service import RebuildDataError, RebuildLockError, RebuildResult
from app.schemas import get_current_analytics_date

TEST_PROJECT_1_ID = 9981
TEST_PROJECT_2_ID = 9982
TEST_BOARD_ID = 9983
TEST_COMPANY_ID = 9984
TEST_TASK_ID = 998101
TEST_COL_TODO = 10
TEST_COL_DONE = 12

TEST_MEMBER_ID = 999801
TEST_COLLEAGUE_ID = 999802
TEST_STRANGER_ID = 999803
TEST_ADMIN_ID = 999804

_MARKER_DATES: tuple[dt.date, ...] = (
    dt.date(1970, 1, 1),
    dt.date(1970, 1, 2),
    dt.date(1970, 1, 3),
)


class _FakeAsyncRedis:
    """Лёгкий in-memory заменитель redis.asyncio.Redis для проверки инвалидации кэша."""

    def __init__(self, initial_keys: set[str] | None = None) -> None:
        self.keys: set[str] = set(initial_keys or ())
        self.scanned_patterns: list[str] = []
        self.deleted_keys: list[str] = []

    async def scan_iter(self, match: str = "*") -> AsyncIterator[str]:
        self.scanned_patterns.append(match)
        for key in sorted(self.keys):
            if fnmatch.fnmatch(key, match):
                yield key

    async def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            if key in self.keys:
                self.keys.remove(key)
                self.deleted_keys.append(key)
                removed += 1
        return removed


def _month_bounds(ref: dt.date) -> tuple[dt.date, dt.date]:
    """Возвращает первый и последний день календарного месяца для указанной даты."""
    last_day = calendar.monthrange(ref.year, ref.month)[1]
    return ref.replace(day=1), ref.replace(day=last_day)


def _setup_jwt_keys(monkeypatch: pytest.MonkeyPatch) -> str:
    """Генерирует временную RS256-пару ключей для JWT-тестов."""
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


def _make_headers(priv_pem: str, sub: str, *, role: str = "user") -> dict[str, str]:
    """Создаёт Authorization Bearer-заголовок с подписанным RS256 JWT."""
    token = jwt.encode(
        {
            "sub": sub,
            "aud": "taskflow",
            "client_id": "taskflow",
            "role": role,
            "exp": dt.datetime.now(dt.UTC) + dt.timedelta(minutes=15),
        },
        priv_pem,
        algorithm="RS256",
    )
    return {"Authorization": f"Bearer {token}"}


def _build_php_mock_transport(
    call_counts: dict[str, int],
    *,
    fail_project_2: bool = False,
    task_event_day: dt.date | None = None,
) -> httpx.MockTransport:
    """Создаёт in-memory транспорт для PHPClient с пользователями, проектами и колонками."""
    effective_day = task_event_day or get_current_analytics_date().replace(day=1)
    task_updated_iso = f"{effective_day.isoformat()}T10:00:00Z"

    users_by_passport = {
        "801": {"id": TEST_MEMBER_ID, "passport_id": 801, "roles": []},
        "802": {"id": TEST_COLLEAGUE_ID, "passport_id": 802, "roles": []},
        "803": {"id": TEST_STRANGER_ID, "passport_id": 803, "roles": []},
        "804": {
            "id": TEST_ADMIN_ID,
            "passport_id": 804,
            "roles": [{"name": "admin"}],
        },
    }
    users_by_id = {str(u["id"]): u for u in users_by_passport.values()}

    async def handler(request: httpx.Request) -> httpx.Response:
        call_counts[request.url.path] = call_counts.get(request.url.path, 0) + 1
        if request.url.path == "/users":
            pid = request.url.params.get("passportId")
            user = users_by_passport.get(str(pid))
            return httpx.Response(200, json={"items": [user] if user else []})

        if request.url.path.startswith("/users/"):
            target_id = request.url.path.removeprefix("/users/")
            user = users_by_id.get(target_id)
            if user is None:
                return httpx.Response(404, json={"error": "Not found"})
            return httpx.Response(200, json={"item": user})

        if request.url.path == f"/project/{TEST_PROJECT_1_ID}":
            return httpx.Response(
                200,
                json={"item": {"id": TEST_PROJECT_1_ID, "name": "Alpha Project"}},
            )
        if request.url.path == f"/project/{TEST_PROJECT_2_ID}":
            if fail_project_2:
                return httpx.Response(500, json={"error": "Internal error"})
            return httpx.Response(
                200,
                json={"item": {"id": TEST_PROJECT_2_ID, "name": "Beta Project"}},
            )
        if request.url.path == f"/project/{TEST_PROJECT_1_ID}/member":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"projectId": TEST_PROJECT_1_ID, "userId": TEST_MEMBER_ID},
                        {"projectId": TEST_PROJECT_1_ID, "userId": TEST_COLLEAGUE_ID},
                    ],
                },
            )
        if request.url.path == f"/project/{TEST_PROJECT_1_ID}/board":
            return httpx.Response(
                200,
                json={"items": [{"id": TEST_BOARD_ID, "projectId": TEST_PROJECT_1_ID}]},
            )
        if request.url.path == f"/board/{TEST_BOARD_ID}/column":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": TEST_COL_TODO, "name": "To Do", "isFinal": False},
                        {"id": TEST_COL_DONE, "name": "Done", "isFinal": True},
                    ],
                },
            )
        if request.url.path == "/task":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": TEST_TASK_ID,
                            "projectId": TEST_PROJECT_1_ID,
                            "boardId": TEST_BOARD_ID,
                            "columnId": TEST_COL_DONE,
                            "assignedTo": TEST_MEMBER_ID,
                            "updatedAt": task_updated_iso,
                        },
                    ],
                },
            )
        if request.url.path == f"/task/{TEST_TASK_ID}/sticker":
            return httpx.Response(
                200,
                json={"items": [{"name": "SP", "data": {"value": 5}}]},
            )
        if request.url.path == "/task-priority":
            return httpx.Response(200, json={"items": []})
        return httpx.Response(404, json={"error": "Not found"})

    return httpx.MockTransport(handler)


def _install_php_mock(*, fail_project_2: bool = False) -> dict[str, int]:
    """Подменяет зависимость get_php_client на in-memory мок."""
    call_counts: dict[str, int] = {}
    transport = _build_php_mock_transport(call_counts, fail_project_2=fail_project_2)

    async def override_client() -> AsyncIterator[PHPClient]:
        client = PHPClient(
            base_url="http://webserver",
            max_retries=1,
            retry_backoff=0.0,
            transport=transport,
        )
        await client.connect()
        try:
            yield client
        finally:
            await client.close()

    app.dependency_overrides[get_php_client] = override_client
    return call_counts


async def _cleanup_ktu_and_rebuild_rows() -> None:
    """Очищает только тестовые записи в таблицах аналитики."""
    test_projects = [TEST_PROJECT_1_ID, TEST_PROJECT_2_ID]
    test_users = [TEST_MEMBER_ID, TEST_COLLEAGUE_ID, TEST_STRANGER_ID, TEST_ADMIN_ID]
    async with async_session_factory() as session:
        await session.execute(
            delete(KtuRecordModel).where(KtuRecordModel.project_id.in_(test_projects)),
        )
        await session.execute(
            delete(TaskDwellTimeModel).where(TaskDwellTimeModel.project_id.in_(test_projects)),
        )
        await session.execute(
            delete(UserTaskLoadModel).where(UserTaskLoadModel.user_id.in_(test_users)),
        )
        await session.execute(
            delete(ActionLogModel).where(ActionLogModel.project_id.in_(test_projects)),
        )
        await session.execute(
            delete(AnalyticsSummaryModel).where(
                AnalyticsSummaryModel.scope_type == "project",
                AnalyticsSummaryModel.scope_id.in_(test_projects),
            ),
        )
        await session.execute(
            delete(AnalyticsSummaryModel).where(
                AnalyticsSummaryModel.scope_type == "board",
                AnalyticsSummaryModel.scope_id == TEST_BOARD_ID,
            ),
        )
        await session.execute(
            delete(AnalyticsSummaryModel).where(
                AnalyticsSummaryModel.scope_type == "company",
                AnalyticsSummaryModel.scope_id == TEST_COMPANY_ID,
            ),
        )
        await session.execute(
            delete(AnalyticsSummaryModel).where(
                AnalyticsSummaryModel.scope_type == "user",
                AnalyticsSummaryModel.scope_id.in_(test_users),
            ),
        )
        await session.execute(
            delete(AnalyticsSummaryModel).where(
                AnalyticsSummaryModel.scope_type == "system",
                AnalyticsSummaryModel.scope_id == TEST_TASK_ID,
            ),
        )
        await session.commit()


@pytest_asyncio.fixture
async def seeded_ktu_db() -> AsyncIterator[tuple[dt.date, dt.date, dt.date, dt.date]]:
    """Заполняет analytics_ktu_records данными за текущий и предыдущий месяцы."""
    await _cleanup_ktu_and_rebuild_rows()
    today = get_current_analytics_date()
    curr_start, curr_end = _month_bounds(today)
    prev_end = curr_start - dt.timedelta(days=1)
    prev_start, _ = _month_bounds(prev_end)
    now_dt = dt.datetime.now(dt.UTC).replace(tzinfo=None, microsecond=0)

    async with async_session_factory() as session:
        session.add_all(
            [
                KtuRecordModel(
                    user_id=TEST_MEMBER_ID,
                    project_id=TEST_PROJECT_1_ID,
                    period_start=curr_start,
                    period_end=curr_end,
                    user_sp_sum=Decimal("12.00"),
                    total_sp_sum=Decimal("20.00"),
                    ktu_value=Decimal("60.00"),
                    calculated_at=now_dt,
                ),
                KtuRecordModel(
                    user_id=TEST_COLLEAGUE_ID,
                    project_id=TEST_PROJECT_1_ID,
                    period_start=curr_start,
                    period_end=curr_end,
                    user_sp_sum=Decimal("6.00"),
                    total_sp_sum=Decimal("20.00"),
                    ktu_value=Decimal("30.00"),
                    calculated_at=now_dt,
                ),
                KtuRecordModel(
                    user_id=TEST_MEMBER_ID,
                    project_id=TEST_PROJECT_2_ID,
                    period_start=curr_start,
                    period_end=curr_end,
                    user_sp_sum=Decimal("5.00"),
                    total_sp_sum=Decimal("25.00"),
                    ktu_value=Decimal("20.00"),
                    calculated_at=now_dt,
                ),
                KtuRecordModel(
                    user_id=TEST_MEMBER_ID,
                    project_id=TEST_PROJECT_1_ID,
                    period_start=prev_start,
                    period_end=prev_end,
                    user_sp_sum=Decimal("8.00"),
                    total_sp_sum=Decimal("10.00"),
                    ktu_value=Decimal("80.00"),
                    calculated_at=now_dt,
                ),
            ],
        )
        await session.commit()

    try:
        yield curr_start, curr_end, prev_start, prev_end
    finally:
        await _cleanup_ktu_and_rebuild_rows()
        await engine.dispose()


def test_ktu_and_admin_routes_in_openapi_swagger() -> None:
    """Проверяет регистрацию 3 новых эндпоинтов, описаний и DTO-схем в OpenAPI/Swagger."""
    app.openapi_schema = None
    client = TestClient(app)

    resp = client.get("/api/analytics/openapi.json")
    assert resp.status_code == 200
    spec = resp.json()
    paths = spec["paths"]
    schemas = spec["components"]["schemas"]

    assert "/api/analytics/ktu/projects/{projectId}" in paths
    assert "/api/analytics/ktu/users/{userId}" in paths
    assert "/api/analytics/rebuild" in paths

    project_op = paths["/api/analytics/ktu/projects/{projectId}"]["get"]
    user_op = paths["/api/analytics/ktu/users/{userId}"]["get"]
    rebuild_op = paths["/api/analytics/rebuild"]["post"]

    assert "200" in project_op["responses"]
    assert "200" in user_op["responses"]
    assert "202" in rebuild_op["responses"]
    assert rebuild_op["responses"]["202"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/RebuildAcceptedResponse",
    }

    assert "periodStart" in project_op["description"]
    assert "periodStart" in user_op["description"]
    assert "force" in rebuild_op["description"]
    assert "userId" in rebuild_op["description"]

    for op in (project_op, user_op, rebuild_op):
        assert op["responses"]["422"]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/ErrorDto",
        }
        assert op["responses"]["503"]["description"] == "MySQL or PHP backend unavailable"

    for model_name in (
        "ProjectKtuResponse",
        "UserKtuResponse",
        "RebuildRequest",
        "RebuildAcceptedItem",
        "RebuildAcceptedResponse",
        "ErrorDto",
    ):
        assert model_name in schemas
        assert "properties" in schemas[model_name]

    assert "HTTPValidationError" not in schemas


@pytest.mark.asyncio
async def test_ktu_and_admin_auth_rbac_and_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Проверяет 401/403/404/400/422 для всех 3 эндпоинтов КТУ и пересчёта."""
    priv_pem = _setup_jwt_keys(monkeypatch)
    member_headers = _make_headers(priv_pem, sub="801")
    stranger_headers = _make_headers(priv_pem, sub="803")
    admin_headers = _make_headers(priv_pem, sub="804")
    _install_php_mock()

    today = get_current_analytics_date()
    yesterday = (today - dt.timedelta(days=1)).isoformat()
    tomorrow = (today + dt.timedelta(days=1)).isoformat()

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. 401 без токена
            resp_proj_401 = await client.get(
                f"/api/analytics/ktu/projects/{TEST_PROJECT_1_ID}",
            )
            assert resp_proj_401.status_code == 401
            resp_user_401 = await client.get(
                f"/api/analytics/ktu/users/{TEST_MEMBER_ID}",
            )
            assert resp_user_401.status_code == 401
            assert (await client.post("/api/analytics/rebuild")).status_code == 401

            # 2. 403 при отсутствии прав
            resp_proj_403 = await client.get(
                f"/api/analytics/ktu/projects/{TEST_PROJECT_1_ID}",
                headers=stranger_headers,
            )
            assert resp_proj_403.status_code == 403
            assert resp_proj_403.json()["error"]["code"] == 403

            resp_user_403 = await client.get(
                f"/api/analytics/ktu/users/{TEST_MEMBER_ID}",
                headers=stranger_headers,
            )
            assert resp_user_403.status_code == 403
            assert resp_user_403.json()["error"]["code"] == 403

            resp_rebuild_403 = await client.post(
                "/api/analytics/rebuild",
                headers=member_headers,
            )
            assert resp_rebuild_403.status_code == 403
            assert resp_rebuild_403.json() == {
                "error": {"code": 403, "message": "Admin privileges required"},
            }

            # 3. 404 для несуществующего проекта и несуществующего пользователя
            resp_proj_404 = await client.get(
                "/api/analytics/ktu/projects/777777",
                headers=admin_headers,
            )
            assert resp_proj_404.status_code == 404
            assert resp_proj_404.json()["error"]["code"] == 404

            resp_user_404 = await client.get(
                "/api/analytics/ktu/users/99999999",
                headers=admin_headers,
            )
            assert resp_user_404.status_code == 404
            assert resp_user_404.json() == {
                "error": {"code": 404, "message": "User 99999999 not found"},
            }

            resp_rebuild_proj_404 = await client.post(
                "/api/analytics/rebuild",
                headers=admin_headers,
                json={"projectId": 777777},
            )
            assert resp_rebuild_proj_404.status_code == 404
            assert resp_rebuild_proj_404.json() == {
                "error": {"code": 404, "message": "Project 777777 not found"},
            }

            # 4. 400 для неподдерживаемого userId в /rebuild и невалидных периодов
            resp_rebuild_user_400 = await client.post(
                "/api/analytics/rebuild",
                headers=admin_headers,
                json={"userId": TEST_MEMBER_ID},
            )
            assert resp_rebuild_user_400.status_code == 400
            assert resp_rebuild_user_400.json() == {
                "error": {
                    "code": 400,
                    "message": "Filtering rebuild by userId is not supported",
                },
            }

            for url in (
                f"/api/analytics/ktu/projects/{TEST_PROJECT_1_ID}",
                f"/api/analytics/ktu/users/{TEST_MEMBER_ID}",
            ):
                resp_order = await client.get(
                    url,
                    headers=member_headers,
                    params={"periodStart": today.isoformat(), "periodEnd": yesterday},
                )
                assert resp_order.status_code == 400
                assert resp_order.json()["error"]["code"] == 400

                resp_future = await client.get(
                    url,
                    headers=member_headers,
                    params={"periodEnd": tomorrow},
                )
                assert resp_future.status_code == 400
                assert resp_future.json()["error"]["code"] == 400

            resp_rebuild_order = await client.post(
                "/api/analytics/rebuild",
                headers=admin_headers,
                json={"periodStart": today.isoformat(), "periodEnd": yesterday},
            )
            assert resp_rebuild_order.status_code == 400
            assert resp_rebuild_order.json()["error"]["code"] == 400

            resp_rebuild_future = await client.post(
                "/api/analytics/rebuild",
                headers=admin_headers,
                json={"periodStart": tomorrow},
            )
            assert resp_rebuild_future.status_code == 400
            assert resp_rebuild_future.json()["error"]["code"] == 400

            # 5. 422 для невалидных идентификаторов
            assert (
                await client.get("/api/analytics/ktu/projects/0", headers=admin_headers)
            ).status_code == 422
            assert (
                await client.get("/api/analytics/ktu/users/0", headers=admin_headers)
            ).status_code == 422
            resp_rebuild_422 = await client.post(
                "/api/analytics/rebuild",
                headers=admin_headers,
                json={"projectId": 0},
            )
            assert resp_rebuild_422.status_code == 422
            assert resp_rebuild_422.json()["error"]["code"] == 422
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_ktu_and_rebuild_endpoints_return_503_when_mysql_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """КТУ-эндпоинты и POST /rebuild возвращают 503 (ErrorDto) при недоступной MySQL."""
    priv_pem = _setup_jwt_keys(monkeypatch)
    member_headers = _make_headers(priv_pem, sub="801")
    admin_headers = _make_headers(priv_pem, sub="804")
    _install_php_mock()

    class _BrokenSession:
        async def scalars(self, *_args: object, **_kwargs: object) -> object:
            raise OperationalError("SELECT 1", {}, Exception("MySQL down"))

    async def override_broken_session() -> AsyncIterator[AsyncSession]:
        yield cast(AsyncSession, _BrokenSession())

    class _BrokenEngine:
        def connect(self) -> Any:
            raise OperationalError("SELECT 1", {}, Exception("MySQL down"))

    scheduled = False

    async def fail_if_scheduled(**_kwargs: Any) -> None:
        nonlocal scheduled
        scheduled = True

    monkeypatch.setattr(
        admin,
        "_resolve_db_engine",
        lambda _req: cast(AsyncEngine, _BrokenEngine()),
    )
    monkeypatch.setattr(admin, "run_rebuild_task", fail_if_scheduled)

    app.dependency_overrides[get_db_session] = override_broken_session
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for url in (
                f"/api/analytics/ktu/projects/{TEST_PROJECT_1_ID}",
                f"/api/analytics/ktu/users/{TEST_MEMBER_ID}",
            ):
                resp = await client.get(url, headers=member_headers)
                assert resp.status_code == 503
                assert resp.json() == {"error": {"code": 503, "message": "MySQL unavailable"}}

            resp_rebuild = await client.post("/api/analytics/rebuild", headers=admin_headers)
            assert resp_rebuild.status_code == 503
            assert resp_rebuild.json() == {"error": {"code": 503, "message": "MySQL unavailable"}}
            assert not scheduled
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_user_ktu_project_name_parallel_dedup_and_early_abort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_load_project_names дедуплицирует запросы, идёт параллельно и рано выходит при сбое PHP."""
    priv_pem = _setup_jwt_keys(monkeypatch)
    member_headers = _make_headers(priv_pem, sub="801")
    call_counts = _install_php_mock(fail_project_2=True)

    today = get_current_analytics_date()
    curr_start, curr_end = _month_bounds(today)
    prev_end = curr_start - dt.timedelta(days=1)
    prev_start, _ = _month_bounds(prev_end)
    now_dt = dt.datetime.now(dt.UTC).replace(tzinfo=None, microsecond=0)

    fake_rows = [
        KtuRecordModel(
            user_id=TEST_MEMBER_ID,
            project_id=TEST_PROJECT_1_ID,
            period_start=curr_start,
            period_end=curr_end,
            user_sp_sum=Decimal("10.00"),
            total_sp_sum=Decimal("20.00"),
            ktu_value=Decimal("50.00"),
            calculated_at=now_dt,
        ),
        KtuRecordModel(
            user_id=TEST_MEMBER_ID,
            project_id=TEST_PROJECT_1_ID,
            period_start=prev_start,
            period_end=prev_end,
            user_sp_sum=Decimal("8.00"),
            total_sp_sum=Decimal("16.00"),
            ktu_value=Decimal("50.00"),
            calculated_at=now_dt,
        ),
        KtuRecordModel(
            user_id=TEST_MEMBER_ID,
            project_id=TEST_PROJECT_2_ID,
            period_start=curr_start,
            period_end=curr_end,
            user_sp_sum=Decimal("4.00"),
            total_sp_sum=Decimal("10.00"),
            ktu_value=Decimal("40.00"),
            calculated_at=now_dt,
        ),
    ]

    class _FakeScalarResult:
        def all(self) -> list[KtuRecordModel]:
            return fake_rows

    class _FakeSession:
        async def scalars(self, *_args: object, **_kwargs: object) -> _FakeScalarResult:
            return _FakeScalarResult()

    async def override_session() -> AsyncIterator[AsyncSession]:
        yield cast(AsyncSession, _FakeSession())

    app.dependency_overrides[get_db_session] = override_session
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get(
                f"/api/analytics/ktu/users/{TEST_MEMBER_ID}",
                headers=member_headers,
                params={"periodStart": prev_start.isoformat(), "periodEnd": today.isoformat()},
            )
            assert resp.status_code == 200
            items = resp.json()["items"]
            assert len(items) == 3
            assert items[0]["projectName"] == "Alpha Project"
            assert items[1]["projectName"] == "Alpha Project"
            assert items[2]["projectName"] is None
            # Для TEST_PROJECT_1_ID выполнен ровно один вызов PHP API несмотря на 2 записи КТУ
            assert call_counts.get(f"/project/{TEST_PROJECT_1_ID}") == 1
            assert call_counts.get(f"/project/{TEST_PROJECT_2_ID}") == 1
    finally:
        app.dependency_overrides.clear()

    # Проверка параллелизма (Semaphore(5)), 404 без отмены остальных и раннего выхода на сбое PHP
    class _StubPhpClient:
        def __init__(self, *, fail_all: bool) -> None:
            self.fail_all = fail_all
            self.calls = 0
            self.in_flight = 0
            self.max_in_flight = 0

        async def get_project(self, project_id: int, token: str | None = None) -> dict[str, Any]:
            assert token == "tok"
            self.calls += 1
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            try:
                await asyncio.sleep(0.01)
                if self.fail_all:
                    raise PHPClientError("PHP backend unreachable")
                if project_id == 2:
                    raise PHPNotFoundError("Project 2 not found")
                return {"id": project_id, "name": f"Project {project_id}"}
            finally:
                self.in_flight -= 1

    ok_stub = _StubPhpClient(fail_all=False)
    names_ok = await ktu._load_project_names(
        set(range(1, 9)),
        cast(PHPClient, ok_stub),
        token="tok",
    )
    assert ok_stub.calls == 8
    assert ok_stub.max_in_flight <= 5
    assert ok_stub.max_in_flight > 1
    assert names_ok[1] == "Project 1"
    assert names_ok[2] is None
    assert names_ok[8] == "Project 8"

    down_stub = _StubPhpClient(fail_all=True)
    names_down = await ktu._load_project_names(
        set(range(1, 13)),
        cast(PHPClient, down_stub),
        token="tok",
    )
    assert all(val is None for val in names_down.values())
    assert down_stub.calls <= 5


@pytest.mark.asyncio
async def test_rebuild_endpoint_is_non_blocking_202_and_accepts_payload_variants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DoD: POST /api/analytics/rebuild отдаёт 202 до запуска фона и поддерживает все payload."""
    priv_pem = _setup_jwt_keys(monkeypatch)
    admin_headers = _make_headers(priv_pem, sub="804")
    _install_php_mock()

    async def fake_verify_mysql(_db_engine: AsyncEngine) -> None:
        return None

    monkeypatch.setattr(admin, "_verify_mysql_available", fake_verify_mysql)

    events_order: list[str] = []
    captured_calls: list[dict[str, Any]] = []
    release_bg = asyncio.Event()

    async def fake_run_rebuild_task(**kwargs: Any) -> None:
        events_order.append("background_started")
        captured_calls.append(kwargs)
        await release_bg.wait()
        events_order.append("background_finished")

    monkeypatch.setattr(admin, "run_rebuild_task", fake_run_rebuild_task)

    # 1. Прямой ASGI-тест: http.response.start(202) и body отправляются ДО фоновой задачи!
    scope: MutableMapping[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/analytics/rebuild",
        "raw_path": b"/api/analytics/rebuild",
        "root_path": "",
        "query_string": b"",
        "headers": [
            (b"authorization", admin_headers["Authorization"].encode("utf-8")),
            (b"host", b"testserver"),
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }

    async def receive() -> MutableMapping[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    response_sent = asyncio.Event()
    response_status = 0

    async def send(message: MutableMapping[str, Any]) -> None:
        nonlocal response_status
        if message["type"] == "http.response.start":
            response_status = int(message["status"])
            events_order.append(f"response_start:{response_status}")
        elif message["type"] == "http.response.body" and not message.get("more_body", False):
            events_order.append("response_body_complete")
            response_sent.set()

    try:
        asgi_task = asyncio.create_task(app(scope, receive, send))
        try:
            await asyncio.wait_for(response_sent.wait(), timeout=2.0)
            assert response_status == 202
            assert events_order[:2] == ["response_start:202", "response_body_complete"]
            assert "background_finished" not in events_order
        finally:
            release_bg.set()
        await asyncio.wait_for(asgi_task, timeout=2.0)
        assert events_order == [
            "response_start:202",
            "response_body_complete",
            "background_started",
            "background_finished",
        ]

        # 2. Варианты тела запроса: {} и snake_case + force=True
        today = get_current_analytics_date()
        prev_end = today.replace(day=1) - dt.timedelta(days=1)
        prev_start, _ = _month_bounds(prev_end)
        captured_calls.clear()

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp_empty_json = await client.post(
                "/api/analytics/rebuild",
                headers=admin_headers,
                json={},
            )
            assert resp_empty_json.status_code == 202
            empty_item = resp_empty_json.json()["item"]
            assert empty_item["status"] == "accepted"
            assert empty_item["message"] == "Analytics rebuild scheduled"
            assert empty_item["projectId"] is None
            assert empty_item["jobId"]

            resp_filtered = await client.post(
                "/api/analytics/rebuild",
                headers=admin_headers,
                json={
                    "project_id": TEST_PROJECT_1_ID,
                    "period_start": prev_start.isoformat(),
                    "period_end": prev_end.isoformat(),
                    "force": True,
                },
            )
            assert resp_filtered.status_code == 202
            filtered_item = resp_filtered.json()["item"]
            assert filtered_item["status"] == "accepted"
            assert filtered_item["projectId"] == TEST_PROJECT_1_ID
            assert filtered_item["periodStart"] == prev_start.isoformat()
            assert filtered_item["periodEnd"] == prev_end.isoformat()

        assert len(captured_calls) == 2
        assert captured_calls[0]["project_id"] is None
        assert captured_calls[0]["force"] is False
        assert captured_calls[1]["project_id"] == TEST_PROJECT_1_ID
        assert captured_calls[1]["period_start"] == prev_start
        assert captured_calls[1]["period_end"] == prev_end
        assert captured_calls[1]["force"] is True
        assert captured_calls[1]["token"] == admin_headers["Authorization"].removeprefix("Bearer ")
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_run_rebuild_task_success_and_error_resilience(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Проверяет успешный путь, force-таймаут, ошибки блокировки/БД и закрытие PHPClient."""
    now_dt = dt.datetime.now(dt.UTC).replace(tzinfo=None, microsecond=0)
    expected_result = RebuildResult(
        status="completed",
        processed_events=12,
        batches_processed=1,
        skipped_events=0,
        dwell_time_records=4,
        task_load_records=2,
        ktu_records=2,
        summary_records=6,
        cache_keys_invalidated=3,
        project_id=TEST_PROJECT_1_ID,
        period_start=None,
        period_end=None,
        started_at=now_dt,
        finished_at=now_dt,
    )

    fake_php_clients: list[AsyncMock] = []
    recorded_timeouts: list[float] = []

    def make_fake_php_client() -> Any:
        mock_client = AsyncMock(spec=PHPClient)
        fake_php_clients.append(mock_client)
        return mock_client

    monkeypatch.setattr(admin, "_create_background_php_client", make_fake_php_client)

    rebuild_side_effects: list[Any] = [
        expected_result,
        RebuildLockError("lock busy"),
        PHPClientError("PHP 503 during columns fetch"),
        RebuildDataError("historical assignee cannot be recovered"),
        OperationalError("SELECT 1", {}, Exception("mysql gone")),
        RuntimeError("unexpected failure"),
    ]

    class _FakeRebuildService:
        def __init__(self, **kwargs: Any) -> None:
            recorded_timeouts.append(float(kwargs["lock_timeout_seconds"]))

        async def rebuild(self, **_kwargs: Any) -> RebuildResult:
            effect = rebuild_side_effects.pop(0)
            if isinstance(effect, BaseException):
                raise effect
            assert isinstance(effect, RebuildResult)
            return effect

    monkeypatch.setattr(admin, "RebuildService", _FakeRebuildService)

    secret_token = "super-secret-jwt-token-must-not-log"
    with caplog.at_level(logging.INFO):
        res_ok = await admin.run_rebuild_task(
            job_id="job-ok",
            db_engine=engine,
            project_id=TEST_PROJECT_1_ID,
            force=True,
            token=secret_token,
        )
        res_lock = await admin.run_rebuild_task(
            job_id="job-lock",
            db_engine=engine,
            force=False,
            token=secret_token,
        )
        res_php = await admin.run_rebuild_task(
            job_id="job-php",
            db_engine=engine,
            token=secret_token,
        )
        res_data = await admin.run_rebuild_task(
            job_id="job-data",
            db_engine=engine,
            token=secret_token,
        )
        res_db = await admin.run_rebuild_task(
            job_id="job-db",
            db_engine=engine,
            token=secret_token,
        )
        res_boom = await admin.run_rebuild_task(
            job_id="job-boom",
            db_engine=engine,
            token=secret_token,
        )

    assert res_ok == expected_result
    assert res_lock is None
    assert res_php is None
    assert res_data is None
    assert res_db is None
    assert res_boom is None
    assert recorded_timeouts == [120.0, 60.0, 60.0, 60.0, 60.0, 60.0]
    assert len(fake_php_clients) == 6
    for mock_client in fake_php_clients:
        mock_client.connect.assert_awaited_once()
        mock_client.close.assert_awaited_once()
    assert all(secret_token not in rec.getMessage() for rec in caplog.records)

    # Проверка helper-функций извлечения зависимостей и RedisClient.from_existing
    class _FakeState:
        db_engine: Any = None
        redis: Any = None

    class _FakeApp:
        state = _FakeState()

    class _FakeRequest:
        app = _FakeApp()

    req = cast(Request, _FakeRequest())
    assert admin._resolve_db_engine(req) is engine
    assert admin._resolve_optional_redis_client(req) is None

    wrapped_redis = RedisClient(redis_url="redis://localhost:6379/0")
    req.app.state.redis = wrapped_redis
    assert admin._resolve_optional_redis_client(req) is wrapped_redis

    fake_raw_redis = _FakeAsyncRedis({"analytics:ktu:1", "analytics:other:2"})
    req.app.state.redis = fake_raw_redis
    resolved = admin._resolve_optional_redis_client(req)
    assert isinstance(resolved, RedisClient)
    deleted = await resolved.invalidate_by_pattern("analytics:ktu:*")
    assert deleted == 1
    assert fake_raw_redis.deleted_keys == ["analytics:ktu:1"]


@pytest.mark.asyncio
async def test_ktu_endpoints_end_to_end_mysql(
    monkeypatch: pytest.MonkeyPatch,
    seeded_ktu_db: tuple[dt.date, dt.date, dt.date, dt.date],
) -> None:
    """Сквозной тест GET /ktu/projects/{projectId} и GET /ktu/users/{userId} с реальной MySQL."""
    curr_start, curr_end, prev_start, prev_end = seeded_ktu_db
    priv_pem = _setup_jwt_keys(monkeypatch)
    member_headers = _make_headers(priv_pem, sub="801")
    admin_headers = _make_headers(priv_pem, sub="804")
    call_counts = _install_php_mock()

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. GET /ktu/projects/{projectId} за текущий месяц по умолчанию
            resp_proj = await client.get(
                f"/api/analytics/ktu/projects/{TEST_PROJECT_1_ID}",
                headers=member_headers,
            )
            assert resp_proj.status_code == 200
            assert resp_proj.json() == {
                "items": [
                    {
                        "userId": TEST_MEMBER_ID,
                        "projectId": TEST_PROJECT_1_ID,
                        "userSpSum": 12.0,
                        "totalSpSum": 20.0,
                        "ktuValue": 60.0,
                        "periodStart": curr_start.isoformat(),
                        "periodEnd": curr_end.isoformat(),
                    },
                    {
                        "userId": TEST_COLLEAGUE_ID,
                        "projectId": TEST_PROJECT_1_ID,
                        "userSpSum": 6.0,
                        "totalSpSum": 20.0,
                        "ktuValue": 30.0,
                        "periodStart": curr_start.isoformat(),
                        "periodEnd": curr_end.isoformat(),
                    },
                ],
            }

            # 2. GET /ktu/projects/{projectId} за предыдущий месяц
            resp_proj_prev = await client.get(
                f"/api/analytics/ktu/projects/{TEST_PROJECT_1_ID}",
                headers=admin_headers,
                params={
                    "periodStart": prev_start.isoformat(),
                    "periodEnd": prev_end.isoformat(),
                },
            )
            assert resp_proj_prev.status_code == 200
            assert resp_proj_prev.json() == {
                "items": [
                    {
                        "userId": TEST_MEMBER_ID,
                        "projectId": TEST_PROJECT_1_ID,
                        "userSpSum": 8.0,
                        "totalSpSum": 10.0,
                        "ktuValue": 80.0,
                        "periodStart": prev_start.isoformat(),
                        "periodEnd": prev_end.isoformat(),
                    },
                ],
            }

            # 3. Пустая коллекция за период без данных -> 200 OK
            resp_proj_empty = await client.get(
                f"/api/analytics/ktu/projects/{TEST_PROJECT_1_ID}",
                headers=member_headers,
                params={"periodStart": "2020-01-01", "periodEnd": "2020-01-31"},
            )
            assert resp_proj_empty.status_code == 200
            assert resp_proj_empty.json() == {"items": []}

            # 4. GET /ktu/users/{userId} по всем проектам (сам пользователь — без лишнего /users/id)
            resp_user = await client.get(
                f"/api/analytics/ktu/users/{TEST_MEMBER_ID}",
                headers=member_headers,
            )
            assert resp_user.status_code == 200
            assert call_counts.get(f"/users/{TEST_MEMBER_ID}", 0) == 0
            assert resp_user.json() == {
                "items": [
                    {
                        "userId": TEST_MEMBER_ID,
                        "projectId": TEST_PROJECT_1_ID,
                        "projectName": "Alpha Project",
                        "userSpSum": 12.0,
                        "totalSpSum": 20.0,
                        "ktuValue": 60.0,
                        "periodStart": curr_start.isoformat(),
                        "periodEnd": curr_end.isoformat(),
                    },
                    {
                        "userId": TEST_MEMBER_ID,
                        "projectId": TEST_PROJECT_2_ID,
                        "projectName": "Beta Project",
                        "userSpSum": 5.0,
                        "totalSpSum": 25.0,
                        "ktuValue": 20.0,
                        "periodStart": curr_start.isoformat(),
                        "periodEnd": curr_end.isoformat(),
                    },
                ],
            }

            # Админ запрашивает другого существующего пользователя -> проверяется GET /users/{id}
            resp_user_as_admin = await client.get(
                f"/api/analytics/ktu/users/{TEST_COLLEAGUE_ID}",
                headers=admin_headers,
            )
            assert resp_user_as_admin.status_code == 200
            assert call_counts.get(f"/users/{TEST_COLLEAGUE_ID}") == 1
            assert len(resp_user_as_admin.json()["items"]) == 1
            assert resp_user_as_admin.json()["items"][0]["ktuValue"] == 30.0

            # 5. Существующий пользователь без записей КТУ -> 200 OK с пустым списком
            resp_user_empty = await client.get(
                f"/api/analytics/ktu/users/{TEST_STRANGER_ID}",
                headers=admin_headers,
            )
            assert resp_user_empty.status_code == 200
            assert resp_user_empty.json() == {"items": []}
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_rebuild_endpoint_end_to_end_mysql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сквозной тест POST /api/analytics/rebuild с MySQL, Redis-инвалидацией и полным cleanup."""
    await _cleanup_ktu_and_rebuild_rows()
    priv_pem = _setup_jwt_keys(monkeypatch)
    admin_headers = _make_headers(priv_pem, sub="804")
    call_counts = _install_php_mock()

    event_day = get_current_analytics_date().replace(day=1)
    bg_transport = _build_php_mock_transport(call_counts, task_event_day=event_day)
    monkeypatch.setattr(
        admin,
        "_create_background_php_client",
        lambda: PHPClient(
            base_url="http://webserver",
            max_retries=1,
            retry_backoff=0.0,
            transport=bg_transport,
        ),
    )

    t_09 = dt.datetime.combine(event_day, dt.time(9, 0, 0))
    t_10 = dt.datetime.combine(event_day, dt.time(10, 0, 0))

    # Снимок исходных system-строк, чтобы не оставлять dedup-маркеры и system(0) после теста
    async with async_session_factory() as session:
        pre_marker_ids = set(
            (
                await session.scalars(
                    select(AnalyticsSummaryModel.id).where(
                        AnalyticsSummaryModel.scope_type == "system",
                        AnalyticsSummaryModel.period_start.in_(_MARKER_DATES),
                    ),
                )
            ).all(),
        )
        pre_system_zero_rows = [
            (
                row.metric_key,
                Decimal(row.metric_value),
                row.period_start,
                row.period_end,
                row.calculated_at,
            )
            for row in (
                await session.scalars(
                    select(AnalyticsSummaryModel).where(
                        AnalyticsSummaryModel.scope_type == "system",
                        AnalyticsSummaryModel.scope_id == 0,
                        or_(
                            AnalyticsSummaryModel.period_start.is_(None),
                            AnalyticsSummaryModel.period_start == event_day,
                        ),
                    ),
                )
            ).all()
        ]

        session.add_all(
            [
                ActionLogModel(
                    user_id=TEST_MEMBER_ID,
                    action_type="TaskCreated",
                    entity_type="Task",
                    entity_id=TEST_TASK_ID,
                    project_id=TEST_PROJECT_1_ID,
                    board_id=TEST_BOARD_ID,
                    company_id=TEST_COMPANY_ID,
                    metadata_={
                        "column_id": TEST_COL_TODO,
                        "assignedTo": TEST_MEMBER_ID,
                    },
                    created_at=t_09,
                ),
                ActionLogModel(
                    user_id=TEST_MEMBER_ID,
                    action_type="TaskMovedToColumn",
                    entity_type="Task",
                    entity_id=TEST_TASK_ID,
                    project_id=TEST_PROJECT_1_ID,
                    board_id=TEST_BOARD_ID,
                    company_id=TEST_COMPANY_ID,
                    metadata_={
                        "oldColumnId": TEST_COL_TODO,
                        "newColumnId": TEST_COL_DONE,
                    },
                    created_at=t_10,
                ),
            ],
        )
        await session.commit()

    had_redis_attr = hasattr(app.state, "redis")
    prev_redis = getattr(app.state, "redis", None)
    fake_redis = _FakeAsyncRedis(
        {
            f"analytics:summary:project:{TEST_PROJECT_1_ID}:all:all",
            f"analytics:ktu:project:{TEST_PROJECT_1_ID}",
            "analytics:unrelated:keep",
        },
    )
    app.state.redis = fake_redis

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/api/analytics/rebuild",
                headers=admin_headers,
                json={"projectId": TEST_PROJECT_1_ID},
            )
            assert resp.status_code == 202
            body = resp.json()["item"]
            assert body["status"] == "accepted"
            assert body["projectId"] == TEST_PROJECT_1_ID

        assert f"analytics:summary:project:{TEST_PROJECT_1_ID}:all:all" in fake_redis.deleted_keys
        assert f"analytics:ktu:project:{TEST_PROJECT_1_ID}" in fake_redis.deleted_keys
        assert "analytics:unrelated:keep" in fake_redis.keys

        async with async_session_factory() as session:
            dwell_rows = list(
                (
                    await session.scalars(
                        select(TaskDwellTimeModel).where(
                            TaskDwellTimeModel.project_id == TEST_PROJECT_1_ID,
                        ),
                    )
                ).all(),
            )
            ktu_rows = list(
                (
                    await session.scalars(
                        select(KtuRecordModel).where(
                            KtuRecordModel.project_id == TEST_PROJECT_1_ID,
                        ),
                    )
                ).all(),
            )

        assert len(dwell_rows) >= 1
        closed_todo = [r for r in dwell_rows if r.column_id == TEST_COL_TODO]
        assert len(closed_todo) == 1
        assert closed_todo[0].dwell_seconds == 3600

        assert len(ktu_rows) == 2
        ktu_by_user = {row.user_id: Decimal(row.ktu_value) for row in ktu_rows}
        assert ktu_by_user == {
            TEST_MEMBER_ID: Decimal("100.00"),
            TEST_COLLEAGUE_ID: Decimal("0.00"),
        }

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp_ktu = await client.get(
                f"/api/analytics/ktu/projects/{TEST_PROJECT_1_ID}",
                headers=admin_headers,
            )
            assert resp_ktu.status_code == 200
            ktu_items = resp_ktu.json()["items"]
            assert [(item["userId"], item["ktuValue"]) for item in ktu_items] == [
                (TEST_MEMBER_ID, 100.0),
                (TEST_COLLEAGUE_ID, 0.0),
            ]
    finally:
        if had_redis_attr:
            app.state.redis = prev_redis
        elif hasattr(app.state, "redis"):
            delattr(app.state, "redis")
        app.dependency_overrides.clear()
        await _cleanup_ktu_and_rebuild_rows()
        async with async_session_factory() as session:
            marker_delete = delete(AnalyticsSummaryModel).where(
                AnalyticsSummaryModel.scope_type == "system",
                AnalyticsSummaryModel.period_start.in_(_MARKER_DATES),
            )
            if pre_marker_ids:
                marker_delete = marker_delete.where(
                    AnalyticsSummaryModel.id.notin_(pre_marker_ids),
                )
            await session.execute(marker_delete)

            await session.execute(
                delete(AnalyticsSummaryModel).where(
                    AnalyticsSummaryModel.scope_type == "system",
                    AnalyticsSummaryModel.scope_id == 0,
                    or_(
                        AnalyticsSummaryModel.period_start.is_(None),
                        AnalyticsSummaryModel.period_start == event_day,
                    ),
                ),
            )
            if pre_system_zero_rows:
                session.add_all(
                    [
                        AnalyticsSummaryModel(
                            scope_type="system",
                            scope_id=0,
                            metric_key=metric_key,
                            metric_value=metric_value,
                            period_start=period_start,
                            period_end=period_end,
                            calculated_at=calculated_at,
                        )
                        for (
                            metric_key,
                            metric_value,
                            period_start,
                            period_end,
                            calculated_at,
                        ) in pre_system_zero_rows
                    ],
                )
            await session.commit()
        await engine.dispose()
