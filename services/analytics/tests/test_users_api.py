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
    KtuRecordModel,
    UserTaskLoadModel,
    async_session_factory,
    engine,
    get_db_session,
)
from app.infrastructure.php_client import PHPClient
from app.main import app

TEST_USER_ID = 998501
TEST_OTHER_USER_ID = 998502
TEST_ADMIN_ID = 998503
TEST_EMPTY_USER_ID = 998504
TEST_MISSING_USER_ID = 998999
TEST_PROJECT_1 = 9981
TEST_PROJECT_2 = 9982
TEST_BOARD_1 = 9983
TEST_COMPANY_1 = 9984
TEST_COMPANY_2 = 9985


def _setup_jwt_keys(monkeypatch: pytest.MonkeyPatch) -> str:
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


def _install_php_mock(
    *,
    fail_entity_lookups: bool = False,
    fail_board_lookups: bool = False,
) -> None:
    users_by_id: dict[int, dict[str, object]] = {
        TEST_USER_ID: {"id": TEST_USER_ID, "passport_id": 801, "roles": []},
        TEST_OTHER_USER_ID: {"id": TEST_OTHER_USER_ID, "passport_id": 802, "roles": []},
        TEST_ADMIN_ID: {
            "id": TEST_ADMIN_ID,
            "passport_id": 803,
            "roles": [{"name": "admin"}],
        },
        TEST_EMPTY_USER_ID: {"id": TEST_EMPTY_USER_ID, "passport_id": 804, "roles": []},
    }

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users":
            pid = request.url.params.get("passportId")
            users_by_passport = {
                "801": users_by_id[TEST_USER_ID],
                "802": users_by_id[TEST_OTHER_USER_ID],
                "803": users_by_id[TEST_ADMIN_ID],
                "804": users_by_id[TEST_EMPTY_USER_ID],
            }
            user = users_by_passport.get(str(pid))
            return httpx.Response(200, json={"items": [user] if user else []})

        if request.url.path.startswith("/users/"):
            raw_uid = request.url.path.removeprefix("/users/")
            if raw_uid.isdigit() and int(raw_uid) in users_by_id:
                return httpx.Response(200, json={"item": users_by_id[int(raw_uid)]})
            return httpx.Response(404, json={"error": "User not found"})

        if fail_entity_lookups:
            return httpx.Response(503, json={"error": "PHP backend unavailable"})

        if request.url.path == f"/project/{TEST_PROJECT_1}/board":
            if fail_board_lookups:
                return httpx.Response(503, json={"error": "Boards service unavailable"})
            return httpx.Response(
                200,
                json={"items": [{"id": TEST_BOARD_1, "projectId": TEST_PROJECT_1}]},
            )
        if request.url.path == f"/project/{TEST_PROJECT_2}/board":
            if fail_board_lookups:
                return httpx.Response(503, json={"error": "Boards service unavailable"})
            return httpx.Response(200, json={"items": []})

        if request.url.path == f"/project/{TEST_PROJECT_1}":
            return httpx.Response(200, json={"item": {"id": TEST_PROJECT_1, "name": "Core CRM"}})
        if request.url.path == f"/project/{TEST_PROJECT_2}":
            return httpx.Response(200, json={"item": {"id": TEST_PROJECT_2, "name": "Mobile App"}})
        if request.url.path == f"/company/{TEST_COMPANY_1}":
            return httpx.Response(200, json={"item": {"id": TEST_COMPANY_1, "name": "Script HQ"}})
        if request.url.path == f"/company/{TEST_COMPANY_2}":
            return httpx.Response(200, json={"item": {"id": TEST_COMPANY_2, "name": "Beta Lab"}})

        return httpx.Response(404, json={"error": "Not found"})

    async def override_client() -> AsyncIterator[PHPClient]:
        client = PHPClient(
            base_url="http://webserver",
            retry_backoff=0.01,
            transport=httpx.MockTransport(handler),
        )
        await client.connect()
        try:
            yield client
        finally:
            await client.close()

    app.dependency_overrides[get_php_client] = override_client


async def _cleanup_user_api_rows() -> None:
    user_ids = [
        TEST_USER_ID,
        TEST_OTHER_USER_ID,
        TEST_ADMIN_ID,
        TEST_EMPTY_USER_ID,
        TEST_MISSING_USER_ID,
    ]
    project_ids = [TEST_PROJECT_1, TEST_PROJECT_2]
    async with async_session_factory() as session:
        await session.execute(delete(ActionLogModel).where(ActionLogModel.user_id.in_(user_ids)))
        await session.execute(
            delete(UserTaskLoadModel).where(UserTaskLoadModel.user_id.in_(user_ids)),
        )
        await session.execute(
            delete(KtuRecordModel).where(KtuRecordModel.project_id.in_(project_ids)),
        )
        await session.execute(
            delete(AnalyticsSummaryModel).where(
                AnalyticsSummaryModel.scope_type == "user",
                AnalyticsSummaryModel.scope_id.in_(user_ids),
            ),
        )
        await session.commit()


@pytest_asyncio.fixture(autouse=True)
async def _isolated_user_api_state() -> AsyncIterator[None]:
    app.dependency_overrides.clear()
    await engine.dispose()
    await _cleanup_user_api_rows()
    try:
        yield
    finally:
        app.dependency_overrides.clear()
        await _cleanup_user_api_rows()
        await engine.dispose()


@pytest.mark.asyncio
async def test_users_routes_registered_in_openapi_swagger() -> None:
    """Verify all 5 /api/analytics/users/* routes and period params appear in OpenAPI."""
    app.openapi_schema = None
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/api/analytics/openapi.json")
        assert resp.status_code == 200
        schema = resp.json()

    paths = schema["paths"]
    expected_paths = (
        "/api/analytics/users/{userId}/summary",
        "/api/analytics/users/{userId}/actions",
        "/api/analytics/users/{userId}/task-load",
        "/api/analytics/users/{userId}/projects",
        "/api/analytics/users/{userId}/companies",
    )
    for path in expected_paths:
        assert path in paths
        get_op = paths[path]["get"]
        param_names = {p["name"] for p in get_op.get("parameters", [])}
        assert "userId" in param_names
        assert "periodStart" in param_names
        assert "periodEnd" in param_names

    actions_params = {
        p["name"] for p in paths["/api/analytics/users/{userId}/actions"]["get"]["parameters"]
    }
    assert {"page", "perPage"}.issubset(actions_params)


@pytest.mark.asyncio
async def test_users_endpoints_auth_rbac_and_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify 401 unauthenticated, 403 foreign userId, 400 invalid period, and 422 pagination."""
    priv_pem = _setup_jwt_keys(monkeypatch)
    _install_php_mock()
    user_headers = _make_headers(priv_pem, sub="801")
    admin_headers = _make_headers(priv_pem, sub="803", role="admin")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        unauth = await client.get(f"/api/analytics/users/{TEST_USER_ID}/summary")
        assert unauth.status_code == 401

        for suffix in ("summary", "actions", "task-load", "projects", "companies"):
            forbidden = await client.get(
                f"/api/analytics/users/{TEST_OTHER_USER_ID}/{suffix}",
                headers=user_headers,
            )
            assert forbidden.status_code == 403

            admin_ok = await client.get(
                f"/api/analytics/users/{TEST_OTHER_USER_ID}/{suffix}",
                headers=admin_headers,
            )
            assert admin_ok.status_code == 200

            bad_period = await client.get(
                f"/api/analytics/users/{TEST_USER_ID}/{suffix}",
                params={"periodStart": "2026-12-10", "periodEnd": "2026-12-01"},
                headers=user_headers,
            )
            assert bad_period.status_code == 400
            assert bad_period.json()["error"]["code"] == 400

        bad_page = await client.get(
            f"/api/analytics/users/{TEST_USER_ID}/actions",
            params={"page": 0, "perPage": 10},
            headers=user_headers,
        )
        assert bad_page.status_code == 422

        bad_per_page = await client.get(
            f"/api/analytics/users/{TEST_USER_ID}/actions",
            params={"page": 1, "perPage": 500},
            headers=user_headers,
        )
        assert bad_per_page.status_code == 422


@pytest.mark.asyncio
async def test_users_endpoints_return_404_for_missing_user_and_200_for_empty_existing_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Return 404 ErrorDto for unknown userId across all 5 routes, 200 for existing empty user."""
    priv_pem = _setup_jwt_keys(monkeypatch)
    _install_php_mock()
    admin_headers = _make_headers(priv_pem, sub="803", role="admin")
    empty_user_headers = _make_headers(priv_pem, sub="804")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for suffix in ("summary", "actions", "task-load", "projects", "companies"):
            missing_resp = await client.get(
                f"/api/analytics/users/{TEST_MISSING_USER_ID}/{suffix}",
                headers=admin_headers,
            )
            assert missing_resp.status_code == 404
            err = missing_resp.json()["error"]
            assert err["code"] == 404
            assert str(TEST_MISSING_USER_ID) in err["message"]

            existing_empty_resp = await client.get(
                f"/api/analytics/users/{TEST_EMPTY_USER_ID}/{suffix}",
                headers=empty_user_headers,
            )
            assert existing_empty_resp.status_code == 200


@pytest.mark.asyncio
async def test_users_all_five_endpoints_end_to_end_and_period_filters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify all 5 user endpoints end-to-end with MySQL data and consistent period filtering."""
    priv_pem = _setup_jwt_keys(monkeypatch)
    _install_php_mock()
    headers = _make_headers(priv_pem, sub="801")

    oct_day = dt.date(2026, 8, 1)
    aug_day_1 = dt.date(2026, 8, 3)
    aug_day_2 = dt.date(2026, 8, 4)

    async with async_session_factory() as session:
        session.add_all(
            [
                ActionLogModel(
                    user_id=TEST_USER_ID,
                    action_type="task.created",
                    entity_type="task",
                    entity_id=101,
                    project_id=TEST_PROJECT_2,
                    board_id=TEST_BOARD_1,
                    company_id=TEST_COMPANY_2,
                    metadata_={"source": "before"},
                    created_at=dt.datetime(2026, 8, 1, 11, 0, 0),
                ),
                ActionLogModel(
                    user_id=TEST_USER_ID,
                    action_type="task.created",
                    entity_type="task",
                    entity_id=102,
                    project_id=TEST_PROJECT_1,
                    board_id=TEST_BOARD_1,
                    company_id=TEST_COMPANY_1,
                    metadata_={"source": "in1"},
                    created_at=dt.datetime(2026, 8, 3, 9, 0, 0),
                ),
                ActionLogModel(
                    user_id=TEST_USER_ID,
                    action_type="task.moved",
                    entity_type="task",
                    entity_id=102,
                    project_id=TEST_PROJECT_1,
                    board_id=TEST_BOARD_1,
                    company_id=TEST_COMPANY_1,
                    metadata_={"source": "in2"},
                    created_at=dt.datetime(2026, 8, 4, 14, 30, 0),
                ),
                UserTaskLoadModel(
                    user_id=TEST_USER_ID,
                    project_id=None,
                    date=oct_day,
                    total_tasks=4,
                    active_tasks=3,
                    completed_tasks=1,
                ),
                UserTaskLoadModel(
                    user_id=TEST_USER_ID,
                    project_id=None,
                    date=aug_day_1,
                    total_tasks=6,
                    active_tasks=4,
                    completed_tasks=2,
                ),
                UserTaskLoadModel(
                    user_id=TEST_USER_ID,
                    project_id=None,
                    date=aug_day_2,
                    total_tasks=8,
                    active_tasks=2,
                    completed_tasks=6,
                ),
                KtuRecordModel(
                    user_id=TEST_USER_ID,
                    project_id=TEST_PROJECT_1,
                    period_start=dt.date(2026, 8, 3),
                    period_end=dt.date(2026, 8, 4),
                    user_sp_sum=Decimal("15.00"),
                    total_sp_sum=Decimal("40.00"),
                    ktu_value=Decimal("37.50"),
                    calculated_at=dt.datetime(2026, 8, 4, 12, 0, 0),
                ),
                KtuRecordModel(
                    user_id=TEST_USER_ID,
                    project_id=TEST_PROJECT_2,
                    period_start=dt.date(2026, 8, 1),
                    period_end=dt.date(2026, 8, 1),
                    user_sp_sum=Decimal("10.00"),
                    total_sp_sum=Decimal("50.00"),
                    ktu_value=Decimal("20.00"),
                    calculated_at=dt.datetime(2026, 8, 1, 12, 0, 0),
                ),
                AnalyticsSummaryModel(
                    scope_type="user",
                    scope_id=TEST_USER_ID,
                    metric_key=f"project_membership.{TEST_PROJECT_1}",
                    metric_value=Decimal("1"),
                    period_start=None,
                    period_end=None,
                    calculated_at=dt.datetime(2026, 8, 3, 10, 0, 0),
                ),
                AnalyticsSummaryModel(
                    scope_type="user",
                    scope_id=TEST_USER_ID,
                    metric_key=f"project_boards.{TEST_PROJECT_1}",
                    metric_value=Decimal("3"),
                    period_start=None,
                    period_end=None,
                    calculated_at=dt.datetime(2026, 8, 3, 10, 0, 0),
                ),
                AnalyticsSummaryModel(
                    scope_type="user",
                    scope_id=TEST_USER_ID,
                    metric_key=f"project_membership.{TEST_PROJECT_2}",
                    metric_value=Decimal("1"),
                    period_start=None,
                    period_end=None,
                    calculated_at=dt.datetime(2026, 8, 1, 10, 0, 0),
                ),
                AnalyticsSummaryModel(
                    scope_type="user",
                    scope_id=TEST_USER_ID,
                    metric_key=f"project_boards.{TEST_PROJECT_2}",
                    metric_value=Decimal("2"),
                    period_start=None,
                    period_end=None,
                    calculated_at=dt.datetime(2026, 8, 1, 10, 0, 0),
                ),
                AnalyticsSummaryModel(
                    scope_type="user",
                    scope_id=TEST_USER_ID,
                    metric_key=f"company_membership.{TEST_COMPANY_1}.owner",
                    metric_value=Decimal("1"),
                    period_start=None,
                    period_end=None,
                    calculated_at=dt.datetime(2026, 8, 3, 10, 0, 0),
                ),
                AnalyticsSummaryModel(
                    scope_type="user",
                    scope_id=TEST_USER_ID,
                    metric_key=f"company_membership.{TEST_COMPANY_2}.developer",
                    metric_value=Decimal("1"),
                    period_start=None,
                    period_end=None,
                    calculated_at=dt.datetime(2026, 8, 1, 10, 0, 0),
                ),
            ],
        )
        await session.commit()

    window_params = {"periodStart": "2026-08-03", "periodEnd": "2026-08-04"}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Summary with period filter must match /projects and /companies counts (1 each)
        summary_resp = await client.get(
            f"/api/analytics/users/{TEST_USER_ID}/summary",
            params=window_params,
            headers=headers,
        )
        assert summary_resp.status_code == 200
        summary_item = summary_resp.json()["item"]
        assert summary_item["userId"] == TEST_USER_ID
        assert summary_item["totalActions"] == 2
        assert summary_item["actionsByType"] == {"task.created": 1, "task.moved": 1}
        assert summary_item["taskLoad"] == {"total": 8, "active": 2, "completed": 6}
        assert summary_item["activeProjects"] == 1
        assert summary_item["companies"] == 1
        assert summary_item["ktuSummary"] == [
            {"projectId": TEST_PROJECT_1, "projectName": "Core CRM", "ktu": 37.5},
        ]
        assert summary_item["periodStart"] == "2026-08-03"
        assert summary_item["periodEnd"] == "2026-08-04"

        # 2. Actions with pagination (page, perPage) & period filter
        actions_p1 = await client.get(
            f"/api/analytics/users/{TEST_USER_ID}/actions",
            params={**window_params, "page": 1, "perPage": 1},
            headers=headers,
        )
        assert actions_p1.status_code == 200
        actions_body = actions_p1.json()
        assert len(actions_body["items"]) == 1
        assert actions_body["items"][0]["actionType"] == "task.moved"
        assert actions_body["_meta"] == {"total": 2, "page": 1, "limit": 1, "pages": 2}

        # 3. Task load
        load_resp = await client.get(
            f"/api/analytics/users/{TEST_USER_ID}/task-load",
            params=window_params,
            headers=headers,
        )
        assert load_resp.status_code == 200
        load_item = load_resp.json()["item"]
        assert load_item["userId"] == TEST_USER_ID
        assert load_item["current"] == {"total": 8, "active": 2, "completed": 6}
        assert load_item["avgTotalTasks"] == 7.0
        assert load_item["avgActiveTasks"] == 3.0
        assert load_item["avgCompletedTasks"] == 4.0
        assert len(load_item["history"]) == 2
        assert load_item["periodStart"] == "2026-08-03"
        assert load_item["periodEnd"] == "2026-08-04"

        # 4. Projects (all-time vs period window)
        projects_all = await client.get(
            f"/api/analytics/users/{TEST_USER_ID}/projects",
            headers=headers,
        )
        assert projects_all.status_code == 200
        assert projects_all.json()["item"] == {
            "userId": TEST_USER_ID,
            "activeProjects": 2,
            "accessibleBoards": 5,
            "projectIds": [TEST_PROJECT_1, TEST_PROJECT_2],
        }

        projects_win = await client.get(
            f"/api/analytics/users/{TEST_USER_ID}/projects",
            params=window_params,
            headers=headers,
        )
        assert projects_win.status_code == 200
        assert projects_win.json()["item"] == {
            "userId": TEST_USER_ID,
            "activeProjects": 1,
            "accessibleBoards": 3,
            "projectIds": [TEST_PROJECT_1],
        }

        # 5. Companies (all-time vs period window)
        companies_all = await client.get(
            f"/api/analytics/users/{TEST_USER_ID}/companies",
            headers=headers,
        )
        assert companies_all.status_code == 200
        assert companies_all.json()["item"] == {
            "userId": TEST_USER_ID,
            "companiesCount": 2,
            "rolesDistribution": {"developer": 1, "owner": 1},
            "companies": [
                {"companyId": TEST_COMPANY_1, "companyName": "Script HQ", "role": "owner"},
                {"companyId": TEST_COMPANY_2, "companyName": "Beta Lab", "role": "developer"},
            ],
        }

        companies_win = await client.get(
            f"/api/analytics/users/{TEST_USER_ID}/companies",
            params=window_params,
            headers=headers,
        )
        assert companies_win.status_code == 200
        assert companies_win.json()["item"] == {
            "userId": TEST_USER_ID,
            "companiesCount": 1,
            "rolesDistribution": {"owner": 1},
            "companies": [
                {"companyId": TEST_COMPANY_1, "companyName": "Script HQ", "role": "owner"},
            ],
        }


@pytest.mark.asyncio
async def test_user_projects_returns_503_when_php_boards_lookup_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Return 503 ErrorDto when project_boards metric is absent and PHP API fails."""
    priv_pem = _setup_jwt_keys(monkeypatch)
    _install_php_mock(fail_board_lookups=True)
    headers = _make_headers(priv_pem, sub="801")

    async with async_session_factory() as session:
        session.add(
            AnalyticsSummaryModel(
                scope_type="user",
                scope_id=TEST_USER_ID,
                metric_key=f"project_membership.{TEST_PROJECT_1}",
                metric_value=Decimal("1"),
                period_start=None,
                period_end=None,
                calculated_at=dt.datetime(2026, 8, 3, 10, 0, 0),
            ),
        )
        await session.commit()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get(
            f"/api/analytics/users/{TEST_USER_ID}/projects",
            headers=headers,
        )
        assert resp.status_code == 503
        assert resp.json()["error"]["code"] == 503


@pytest.mark.asyncio
async def test_users_endpoints_return_503_when_mysql_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Return 503 Service Unavailable across all 5 user routes when MySQL fails."""
    priv_pem = _setup_jwt_keys(monkeypatch)
    _install_php_mock()
    headers = _make_headers(priv_pem, sub="801")

    class _BrokenSession:
        async def execute(self, *_args: object, **_kwargs: object) -> None:
            raise OperationalError("SELECT 1", {}, Exception("Connection refused"))

        async def scalars(self, *_args: object, **_kwargs: object) -> None:
            raise OperationalError("SELECT 1", {}, Exception("Connection refused"))

        async def scalar(self, *_args: object, **_kwargs: object) -> None:
            raise OperationalError("SELECT 1", {}, Exception("Connection refused"))

    async def override_broken_db() -> AsyncIterator[AsyncSession]:
        yield _BrokenSession()  # type: ignore[misc]

    app.dependency_overrides[get_db_session] = override_broken_db

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for suffix in ("summary", "actions", "task-load", "projects", "companies"):
            resp = await client.get(
                f"/api/analytics/users/{TEST_USER_ID}/{suffix}",
                headers=headers,
            )
            assert resp.status_code == 503
            assert resp.json()["error"]["code"] == 503
