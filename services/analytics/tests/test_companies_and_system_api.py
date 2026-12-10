import datetime as dt
from collections.abc import AsyncIterator
from decimal import Decimal

import httpx
import jwt
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import delete
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_php_client
from app.infrastructure.db import (
    ActionLogModel,
    AnalyticsSummaryModel,
    TaskDwellTimeModel,
    UserTaskLoadModel,
    async_session_factory,
    engine,
    get_db_session,
)
from app.infrastructure.php_client import PHPClient
from app.main import app

TEST_COMPANY_ID = 9970
TEST_PROJECT_ID = 9971
TEST_BOARD_ID = 9972
TEST_TASK_ID = 99701
TEST_MEMBER_1_ID = 999401
TEST_MEMBER_2_ID = 999402
TEST_STRANGER_ID = 999403
TEST_ADMIN_ID = 999404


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


def _install_php_mock() -> dict[str, int]:
    """Подменяет PHPClient in-memory моком и считает число обращений по путям."""
    call_counts: dict[str, int] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        call_counts[request.url.path] = call_counts.get(request.url.path, 0) + 1
        if request.url.path == "/users":
            pid = request.url.params.get("passportId")
            users_map = {
                "701": {"id": TEST_MEMBER_1_ID, "passport_id": 701, "roles": []},
                "702": {"id": TEST_MEMBER_2_ID, "passport_id": 702, "roles": []},
                "703": {"id": TEST_STRANGER_ID, "passport_id": 703, "roles": []},
                "704": {
                    "id": TEST_ADMIN_ID,
                    "passport_id": 704,
                    "roles": [{"name": "admin"}],
                },
            }
            user = users_map.get(str(pid))
            return httpx.Response(200, json={"items": [user] if user else []})

        if request.url.path == f"/company/{TEST_COMPANY_ID}":
            return httpx.Response(
                200,
                json={
                    "item": {
                        "id": TEST_COMPANY_ID,
                        "name": "Script Agency",
                        "ownerId": TEST_MEMBER_1_ID,
                    },
                },
            )
        if request.url.path == f"/company/{TEST_COMPANY_ID}/member":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "companyId": TEST_COMPANY_ID,
                            "userId": TEST_MEMBER_1_ID,
                            "role": "owner",
                        },
                        {
                            "companyId": TEST_COMPANY_ID,
                            "userId": TEST_MEMBER_2_ID,
                            "role": "developer",
                        },
                    ],
                },
            )
        return httpx.Response(404, json={"error": "Not found"})

    async def override_client() -> AsyncIterator[PHPClient]:
        client = PHPClient(
            base_url="http://webserver",
            transport=httpx.MockTransport(handler),
        )
        await client.connect()
        try:
            yield client
        finally:
            await client.close()

    app.dependency_overrides[get_php_client] = override_client
    return call_counts


async def _cleanup_api_test_rows() -> None:
    """Очищает тестовые записи в таблицах аналитики."""
    test_users = [TEST_MEMBER_1_ID, TEST_MEMBER_2_ID, TEST_STRANGER_ID, TEST_ADMIN_ID]
    async with async_session_factory() as session:
        await session.execute(
            delete(ActionLogModel).where(ActionLogModel.user_id.in_(test_users)),
        )
        await session.execute(
            delete(TaskDwellTimeModel).where(TaskDwellTimeModel.task_id == TEST_TASK_ID),
        )
        await session.execute(
            delete(UserTaskLoadModel).where(UserTaskLoadModel.user_id.in_(test_users)),
        )
        await session.execute(
            delete(AnalyticsSummaryModel).where(
                AnalyticsSummaryModel.scope_type == "company",
                AnalyticsSummaryModel.scope_id == TEST_COMPANY_ID,
            ),
        )
        await session.execute(
            delete(AnalyticsSummaryModel).where(
                AnalyticsSummaryModel.scope_type == "system",
                AnalyticsSummaryModel.scope_id == 999999,
            ),
        )
        await session.commit()


@pytest_asyncio.fixture
async def seeded_api_db() -> AsyncIterator[dt.date]:
    """Создаёт тестовые данные для /companies/* и /system/* и очищает их после теста."""
    await _cleanup_api_test_rows()
    day = dt.date.today() - dt.timedelta(days=2)
    t_10 = dt.datetime.combine(day, dt.time(10, 0, 0))
    t_11 = dt.datetime.combine(day, dt.time(11, 0, 0))
    t_12 = dt.datetime.combine(day, dt.time(12, 0, 0))

    async with async_session_factory() as session:
        session.add_all(
            [
                ActionLogModel(
                    user_id=TEST_MEMBER_1_ID,
                    action_type="task.created",
                    entity_type="task",
                    entity_id=TEST_TASK_ID,
                    project_id=TEST_PROJECT_ID,
                    board_id=TEST_BOARD_ID,
                    company_id=TEST_COMPANY_ID,
                    metadata_={"columnId": 10},
                    created_at=t_10,
                ),
                ActionLogModel(
                    user_id=TEST_MEMBER_1_ID,
                    action_type="task.moved",
                    entity_type="task",
                    entity_id=TEST_TASK_ID,
                    project_id=TEST_PROJECT_ID,
                    board_id=TEST_BOARD_ID,
                    company_id=TEST_COMPANY_ID,
                    metadata_={"oldColumnId": 10, "newColumnId": 11},
                    created_at=t_11,
                ),
                ActionLogModel(
                    user_id=TEST_MEMBER_2_ID,
                    action_type="comment.added",
                    entity_type="task",
                    entity_id=TEST_TASK_ID,
                    project_id=TEST_PROJECT_ID,
                    board_id=TEST_BOARD_ID,
                    company_id=TEST_COMPANY_ID,
                    metadata_={"commentId": 55},
                    created_at=t_12,
                ),
                UserTaskLoadModel(
                    user_id=TEST_MEMBER_1_ID,
                    project_id=None,
                    date=day,
                    total_tasks=6,
                    active_tasks=2,
                    completed_tasks=4,
                ),
                UserTaskLoadModel(
                    user_id=TEST_MEMBER_2_ID,
                    project_id=None,
                    date=day,
                    total_tasks=4,
                    active_tasks=3,
                    completed_tasks=1,
                ),
                TaskDwellTimeModel(
                    task_id=TEST_TASK_ID,
                    column_id=10,
                    project_id=TEST_PROJECT_ID,
                    board_id=TEST_BOARD_ID,
                    entered_at=t_10,
                    left_at=t_12,
                    dwell_seconds=7200,
                    user_id=TEST_MEMBER_1_ID,
                ),
                AnalyticsSummaryModel(
                    scope_type="company",
                    scope_id=TEST_COMPANY_ID,
                    metric_key="total_tasks",
                    metric_value=Decimal("10.0000"),
                    period_start=day,
                    period_end=day,
                    calculated_at=t_12,
                ),
                AnalyticsSummaryModel(
                    scope_type="company",
                    scope_id=TEST_COMPANY_ID,
                    metric_key="active_tasks",
                    metric_value=Decimal("5.0000"),
                    period_start=day,
                    period_end=day,
                    calculated_at=t_12,
                ),
                AnalyticsSummaryModel(
                    scope_type="company",
                    scope_id=TEST_COMPANY_ID,
                    metric_key="completed_tasks",
                    metric_value=Decimal("5.0000"),
                    period_start=day,
                    period_end=day,
                    calculated_at=t_12,
                ),
                # All-time сводка (NULL, NULL) — не должна суммироваться с дневной строкой!
                AnalyticsSummaryModel(
                    scope_type="company",
                    scope_id=TEST_COMPANY_ID,
                    metric_key="total_tasks",
                    metric_value=Decimal("10.0000"),
                    period_start=None,
                    period_end=None,
                    calculated_at=t_12,
                ),
                AnalyticsSummaryModel(
                    scope_type="system",
                    scope_id=999999,
                    metric_key="total_tasks",
                    metric_value=Decimal("25.0000"),
                    period_start=day,
                    period_end=day,
                    calculated_at=t_12,
                ),
                AnalyticsSummaryModel(
                    scope_type="system",
                    scope_id=999999,
                    metric_key="total_tasks",
                    metric_value=Decimal("25.0000"),
                    period_start=None,
                    period_end=None,
                    calculated_at=t_12,
                ),
            ],
        )
        await session.commit()

    try:
        yield day
    finally:
        await _cleanup_api_test_rows()
        await engine.dispose()


@pytest.mark.asyncio
async def test_system_endpoints_require_admin_403_and_401(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DoD: /system/* закрыты проверкой прав администратора (403 для обычных пользователей)."""
    priv_pem = _setup_jwt_keys(monkeypatch)
    user_headers = _make_headers(priv_pem, sub="701", role="user")
    _install_php_mock()

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for url in (
                "/api/analytics/system/summary",
                "/api/analytics/system/actions",
                f"/api/analytics/companies/{TEST_COMPANY_ID}/summary",
                f"/api/analytics/companies/{TEST_COMPANY_ID}/members",
            ):
                resp_unauth = await client.get(url)
                assert resp_unauth.status_code == 401

            for url in (
                "/api/analytics/system/summary",
                "/api/analytics/system/actions",
            ):
                resp_forbidden = await client.get(url, headers=user_headers)
                assert resp_forbidden.status_code == 403
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_companies_and_system_endpoints_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
    seeded_api_db: dt.date,
) -> None:
    """Сквозной тест всех 4 эндпоинтов: RBAC, 404, валидация, пагинация и агрегаты MySQL."""
    priv_pem = _setup_jwt_keys(monkeypatch)
    member_headers = _make_headers(priv_pem, sub="702", role="user")
    stranger_headers = _make_headers(priv_pem, sub="703", role="user")
    admin_headers = _make_headers(priv_pem, sub="704", role="user")
    call_counts = _install_php_mock()

    day_str = seeded_api_db.isoformat()
    period_params = {"periodStart": day_str, "periodEnd": day_str}

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Чужой пользователь -> 403 на /companies/*
            for url in (
                f"/api/analytics/companies/{TEST_COMPANY_ID}/summary",
                f"/api/analytics/companies/{TEST_COMPANY_ID}/members",
            ):
                resp_403 = await client.get(url, headers=stranger_headers)
                assert resp_403.status_code == 403

            # 2. Несуществующая компания -> 404
            resp_404 = await client.get(
                "/api/analytics/companies/999999/summary",
                headers=member_headers,
            )
            assert resp_404.status_code == 404

            # 3. GET /api/analytics/companies/{companyId}/summary (и нет двойных запросов в PHP)
            call_counts.clear()
            resp_comp = await client.get(
                f"/api/analytics/companies/{TEST_COMPANY_ID}/summary",
                params=period_params,
                headers=member_headers,
            )
            assert resp_comp.status_code == 200
            assert call_counts.get(f"/company/{TEST_COMPANY_ID}") == 1
            assert call_counts.get(f"/company/{TEST_COMPANY_ID}/member") == 1
            comp_item = resp_comp.json()["item"]
            assert comp_item["companyId"] == TEST_COMPANY_ID
            assert comp_item["companyName"] == "Script Agency"
            assert comp_item["membersCount"] == 2
            assert comp_item["totalTasks"] == 10
            assert comp_item["activeTasks"] == 5
            assert comp_item["completedTasks"] == 5
            assert comp_item["totalActions"] == 3
            assert comp_item["actionsByType"] == {
                "comment.added": 1,
                "task.created": 1,
                "task.moved": 1,
            }
            assert comp_item["rolesDistribution"] == {"developer": 1, "owner": 1}

            # 3.1. Без periodStart/periodEnd all-time (10) НЕ задваивается с дневной строкой (10)
            resp_comp_all = await client.get(
                f"/api/analytics/companies/{TEST_COMPANY_ID}/summary",
                headers=member_headers,
            )
            assert resp_comp_all.status_code == 200
            assert resp_comp_all.json()["item"]["totalTasks"] == 10

            # 3.2. Период без данных -> 200 OK с пустыми коллекциями (ТЗ п. 8.5)
            empty_day = (seeded_api_db - dt.timedelta(days=30)).isoformat()
            resp_empty = await client.get(
                "/api/analytics/system/actions",
                params={
                    "companyId": TEST_COMPANY_ID,
                    "periodStart": empty_day,
                    "periodEnd": empty_day,
                },
                headers=admin_headers,
            )
            assert resp_empty.status_code == 200
            assert resp_empty.json() == {
                "items": [],
                "_meta": {"total": 0, "page": 1, "limit": 50, "pages": 0},
            }

            # 4. GET /api/analytics/companies/{companyId}/members
            resp_members = await client.get(
                f"/api/analytics/companies/{TEST_COMPANY_ID}/members",
                params=period_params,
                headers=member_headers,
            )
            assert resp_members.status_code == 200
            members_items = resp_members.json()["items"]
            assert [m["userId"] for m in members_items] == [TEST_MEMBER_1_ID, TEST_MEMBER_2_ID]
            assert members_items[0]["totalActions"] == 2
            assert members_items[0]["avgTotalTasks"] == 6.0
            assert members_items[0]["avgCompletedTasks"] == 4.0
            assert members_items[1]["totalActions"] == 1
            assert members_items[1]["role"] == "developer"

            # 5. GET /api/analytics/system/summary (админ из PHP roles -> 200)
            resp_sys_sum = await client.get(
                "/api/analytics/system/summary",
                params=period_params,
                headers=admin_headers,
            )
            assert resp_sys_sum.status_code == 200
            sys_item = resp_sys_sum.json()["item"]
            assert sys_item["totalActions"] >= 3
            assert sys_item["totalTasks"] >= 25
            assert sys_item["activeUsers"] >= 2
            assert sys_item["activeProjects"] >= 1
            assert sys_item["activeCompanies"] >= 1
            assert sys_item["avgDwellSeconds"] is not None
            assert sys_item["avgDwellHuman"] is not None

            # 5.1. /system/summary без периода использует all-time (25), не складывая с дневной (25)
            resp_sys_all = await client.get(
                "/api/analytics/system/summary",
                headers=admin_headers,
            )
            assert resp_sys_all.status_code == 200
            sys_all_tasks = resp_sys_all.json()["item"]["totalTasks"]
            assert 25 <= sys_all_tasks < 50

            # 6. GET /api/analytics/system/actions (пагинация + фильтры + _meta)
            resp_p1 = await client.get(
                "/api/analytics/system/actions",
                params={
                    "companyId": TEST_COMPANY_ID,
                    "page": 1,
                    "limit": 2,
                    **period_params,
                },
                headers=admin_headers,
            )
            assert resp_p1.status_code == 200
            p1_body = resp_p1.json()
            assert p1_body["_meta"] == {"total": 3, "page": 1, "limit": 2, "pages": 2}
            assert len(p1_body["items"]) == 2
            assert p1_body["items"][0]["actionType"] == "comment.added"
            assert p1_body["items"][0]["metadata"] == {"commentId": 55}

            resp_p2 = await client.get(
                "/api/analytics/system/actions",
                params={
                    "companyId": TEST_COMPANY_ID,
                    "page": 2,
                    "limit": 2,
                    **period_params,
                },
                headers=admin_headers,
            )
            assert resp_p2.status_code == 200
            assert len(resp_p2.json()["items"]) == 1
            assert resp_p2.json()["items"][0]["actionType"] == "task.created"

            # 7. Некорректный период (400), дата в будущем (400) и плохая пагинация (422)
            resp_bad_period = await client.get(
                "/api/analytics/system/summary",
                params={
                    "periodStart": day_str,
                    "periodEnd": (seeded_api_db - dt.timedelta(days=2)).isoformat(),
                },
                headers=admin_headers,
            )
            assert resp_bad_period.status_code == 400

            future_str = (dt.date.today() + dt.timedelta(days=5)).isoformat()
            resp_future = await client.get(
                "/api/analytics/system/summary",
                params={"periodEnd": future_str},
                headers=admin_headers,
            )
            assert resp_future.status_code == 400

            resp_bad_limit = await client.get(
                "/api/analytics/system/actions",
                params={"limit": 101},
                headers=admin_headers,
            )
            assert resp_bad_limit.status_code == 422
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_mysql_unavailable_returns_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """При недоступности MySQL эндпоинты возвращают 503 Service Unavailable."""
    priv_pem = _setup_jwt_keys(monkeypatch)
    admin_headers = _make_headers(priv_pem, sub="704", role="admin")
    _install_php_mock()

    class BrokenSession:
        async def execute(self, *_args: object, **_kwargs: object) -> object:
            raise OperationalError("SELECT 1", {}, Exception("db down"))

        async def scalar(self, *_args: object, **_kwargs: object) -> object:
            raise OperationalError("SELECT 1", {}, Exception("db down"))

    async def broken_db_session() -> AsyncIterator[AsyncSession]:
        yield BrokenSession()  # type: ignore[misc]

    app.dependency_overrides[get_db_session] = broken_db_session
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for url in (
                "/api/analytics/system/summary",
                "/api/analytics/system/actions",
                f"/api/analytics/companies/{TEST_COMPANY_ID}/summary",
                f"/api/analytics/companies/{TEST_COMPANY_ID}/members",
            ):
                resp = await client.get(url, headers=admin_headers)
                assert resp.status_code == 503
    finally:
        app.dependency_overrides.clear()
