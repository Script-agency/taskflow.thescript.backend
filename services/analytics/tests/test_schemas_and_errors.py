from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.testclient import TestClient
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.dependencies import CurrentUser, get_period_params, get_php_client, require_admin
from app.api.exception_handlers import (
    BadRequestError,
    EntityNotFoundError,
    ServiceUnavailableError,
    register_exception_handlers,
)
from app.infrastructure.db import get_db_session
from app.infrastructure.php_client import PHPClient
from app.infrastructure.redis_client import RedisUnavailableError
from app.main import app as real_app
from app.schemas import (
    ActionLogItem,
    ActionsFilterParams,
    CollectionDto,
    DwellTimeItem,
    DwellTimeResponse,
    ErrorDto,
    ItemDto,
    PaginatedCollectionDto,
    PaginationMeta,
    PeriodParams,
    RebuildRequest,
    SuccessDto,
    SystemActionsResponse,
    TaskLoadSnapshot,
    UserKtuSummaryItem,
    UserSummaryItem,
    UserSummaryResponse,
    format_dwell_human,
    get_current_analytics_date,
    validate_period,
)


def _raise_with_args(label: str, raw_token: str, payload: list[int]) -> None:
    raise RuntimeError(f"boom: {label} ({len(payload)}, {len(raw_token)})")


def _create_test_app() -> FastAPI:
    test_app = FastAPI()
    register_exception_handlers(test_app)

    @test_app.get("/period")
    async def check_period(
        period: PeriodParams = Depends(get_period_params),
    ) -> DwellTimeResponse:
        assert period is not None
        return DwellTimeResponse(items=[])

    @test_app.post("/period-body", response_model=SuccessDto, response_model_exclude_none=True)
    async def check_period_body(payload: PeriodParams) -> SuccessDto:
        return SuccessDto(data=payload.model_dump(mode="json"))

    @test_app.get("/bad-request")
    async def bad_request() -> None:
        raise BadRequestError("Invalid filter combination", details={"field": "actionType"})

    @test_app.get("/http-none-detail")
    async def http_none_detail() -> None:
        exc = StarletteHTTPException(status_code=400)
        exc.detail = None  # type: ignore[assignment]
        raise exc

    @test_app.get("/not-found/{project_id}")
    async def not_found(project_id: int) -> None:
        raise EntityNotFoundError("Project", project_id)

    @test_app.get("/mysql-down")
    async def mysql_down() -> None:
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    @test_app.get("/redis-down")
    async def redis_down() -> None:
        raise RedisConnectionError("redis connection refused")

    @test_app.get("/redis-unavailable")
    async def redis_unavailable() -> None:
        raise RedisUnavailableError("redis client is not connected")

    @test_app.get("/service-unavailable")
    async def service_unavailable() -> None:
        raise ServiceUnavailableError("Backend unavailable")

    @test_app.get("/pagination")
    async def check_pagination(
        limit: int = Query(default=50, ge=1, le=100),
        period: PeriodParams = Depends(get_period_params),
    ) -> dict[str, int | str | None]:
        return {
            "limit": limit,
            "periodStart": period.periodStart.isoformat() if period.periodStart else None,
        }

    @test_app.get("/empty-paginated", response_model=SystemActionsResponse)
    async def empty_paginated() -> SystemActionsResponse:
        return SystemActionsResponse(
            items=[],
            meta=PaginationMeta(total=0, page=1, limit=50, pages=0),
        )

    @test_app.post("/boom")
    async def boom() -> None:
        _raise_with_args("x" * 150, "super-secret-pass", [1, 2, 3])

    return test_app


def test_user_summary_matches_appendix_b1_format() -> None:
    """Формат ответа сводки пользователя соответствует Приложению B.1 ТЗ."""
    response = UserSummaryResponse(
        item=UserSummaryItem(
            userId=42,
            totalActions=1523,
            actionsByType={
                "task.created": 210,
                "task.moved": 890,
                "task.assigned": 45,
                "comment.added": 378,
            },
            taskLoad=TaskLoadSnapshot(total=12, active=5, completed=7),
            activeProjects=3,
            companies=2,
            ktuSummary=[
                UserKtuSummaryItem(projectId=1, projectName="Project A", ktu=34.5),
                UserKtuSummaryItem(projectId=2, projectName="Project B", ktu=18.2),
            ],
            periodStart=date(2026, 11, 1),
            periodEnd=date(2026, 11, 30),
        ),
    )

    assert response.model_dump(mode="json") == {
        "item": {
            "userId": 42,
            "totalActions": 1523,
            "actionsByType": {
                "task.created": 210,
                "task.moved": 890,
                "task.assigned": 45,
                "comment.added": 378,
            },
            "taskLoad": {"total": 12, "active": 5, "completed": 7},
            "activeProjects": 3,
            "companies": 2,
            "ktuSummary": [
                {"projectId": 1, "projectName": "Project A", "ktu": 34.5},
                {"projectId": 2, "projectName": "Project B", "ktu": 18.2},
            ],
            "periodStart": "2026-11-01",
            "periodEnd": "2026-11-30",
        },
    }


def test_dwell_time_matches_appendix_b2_format() -> None:
    """Формат ответа dwell time соответствует Приложению B.2 ТЗ."""
    response = DwellTimeResponse(
        items=[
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
        ],
    )

    assert response.model_dump(mode="json") == {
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
        ],
    }


def test_core_dto_wrappers_immutability_and_request_models() -> None:
    """Проверяет стандартные обёртки DTO, иммутабельность и валидацию request-моделей."""
    item_dto = ItemDto[dict[str, int]](item={"id": 1})
    assert item_dto.model_dump() == {"item": {"id": 1}}

    empty_collection = CollectionDto[ActionLogItem](items=[])
    assert empty_collection.model_dump() == {"items": []}

    paginated = PaginatedCollectionDto[ActionLogItem](
        items=[],
        meta=PaginationMeta(total=0, page=1, limit=20, pages=0),
    )
    assert paginated.model_dump(by_alias=True) == {
        "items": [],
        "_meta": {"total": 0, "page": 1, "limit": 20, "pages": 0},
    }

    err_simple = ErrorDto.create(code=404, message="Not found", details={})
    assert err_simple.model_dump(exclude_none=True) == {
        "error": {"code": 404, "message": "Not found"},
    }

    err_detailed = ErrorDto.create(code=400, message="Bad", details={"field": "periodStart"})
    assert err_detailed.model_dump(exclude_none=True) == {
        "error": {"code": 400, "message": "Bad", "details": {"field": "periodStart"}},
    }

    assert SuccessDto().model_dump(exclude_none=True) == {"message": "OK"}
    assert SuccessDto(message="Rebuilt", data={"count": 5}).model_dump(exclude_none=True) == {
        "message": "Rebuilt",
        "data": {"count": 5},
    }

    filters = ActionsFilterParams.model_validate(
        {"user_id": 7, "project_id": 3, "action_type": "task.created"},
    )
    assert filters.model_dump(exclude_none=True) == {
        "page": 1,
        "limit": 50,
        "userId": 7,
        "projectId": 3,
        "actionType": "task.created",
    }

    rebuild = RebuildRequest.model_validate({"project_id": 2, "userId": 5, "force": True})
    assert rebuild.model_dump(exclude_none=True) == {"projectId": 2, "userId": 5, "force": True}

    with pytest.raises(ValidationError):
        ActionsFilterParams(userId=0)

    with pytest.raises(ValidationError):
        RebuildRequest(projectId=-1)

    with pytest.raises(ValidationError):
        item_dto.item = {"id": 2}  # type: ignore[misc]


def test_period_validation_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    """Валидатор периода отклоняет start > end и даты в будущем."""
    monkeypatch.delenv("ANALYTICS_TIMEZONE", raising=False)
    today = date.today()
    yesterday = today - timedelta(days=1)
    tomorrow = today + timedelta(days=1)

    validate_period(None, None)
    validate_period(yesterday, today)
    validate_period(today, today)
    assert PeriodParams(periodStart=yesterday, periodEnd=today).periodStart == yesterday
    assert PeriodParams.model_validate({"period_start": yesterday}).periodStart == yesterday

    with pytest.raises(HTTPException) as exc_order:
        validate_period(today, yesterday)
    assert exc_order.value.status_code == 400
    assert exc_order.value.detail == "periodStart cannot be greater than periodEnd"

    with pytest.raises(HTTPException) as exc_future_start:
        validate_period(tomorrow, None)
    assert exc_future_start.value.status_code == 400
    assert exc_future_start.value.detail == "periodStart cannot be in the future"

    with pytest.raises(HTTPException) as exc_future_end:
        validate_period(yesterday, tomorrow)
    assert exc_future_end.value.status_code == 400
    assert exc_future_end.value.detail == "periodEnd cannot be in the future"

    with pytest.raises(ValidationError):
        PeriodParams(periodStart=today, periodEnd=yesterday)

    with pytest.raises(ValidationError):
        PeriodParams(periodEnd=tomorrow)


def test_analytics_timezone_and_invalid_zone_fallback(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Невалидная ANALYTICS_TIMEZONE (включая /UTC, ../UTC, ..) безопасно откатывается."""
    monkeypatch.setenv("ANALYTICS_TIMEZONE", "UTC")
    assert isinstance(get_current_analytics_date(), date)

    for bad_tz in ("Invalid/Timezone_Name", "/UTC", "../UTC", ".."):
        caplog.clear()
        monkeypatch.setenv("ANALYTICS_TIMEZONE", bad_tz)
        with caplog.at_level(logging.WARNING):
            fallback_date = get_current_analytics_date()
        assert fallback_date == date.today()
        assert any("ANALYTICS_TIMEZONE" in rec.message for rec in caplog.records)

    client = TestClient(_create_test_app())
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    for bad_tz in ("/UTC", "../UTC", ".."):
        monkeypatch.setenv("ANALYTICS_TIMEZONE", bad_tz)
        resp_no_period = client.get("/period")
        assert resp_no_period.status_code == 200
        assert resp_no_period.json() == {"items": []}

        resp_with_period = client.get(
            "/period",
            params={"periodStart": yesterday, "periodEnd": yesterday},
        )
        assert resp_with_period.status_code == 200
        assert resp_with_period.json() == {"items": []}


def test_redis_unavailable_graceful_degradation_and_critical_503() -> None:
    """При доступной MySQL и отключённом Redis API отвечает 200; 503 только при сбое без MySQL."""

    class _FakeExecResult:
        def __init__(self, rows: list[tuple[Any, ...]]) -> None:
            self._rows = rows

        def all(self) -> list[tuple[Any, ...]]:
            return self._rows

        def one(self) -> tuple[Any, ...]:
            return self._rows[0]

    class _FakeHealthyConn:
        async def __aenter__(self) -> _FakeHealthyConn:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def execute(self, *_args: object, **_kwargs: object) -> None:
            return None

    class _FakeHealthyEngine:
        def connect(self) -> _FakeHealthyConn:
            return _FakeHealthyConn()

    class _BrokenRedis:
        async def ping(self) -> bool:
            raise RedisConnectionError("redis connection refused")

        async def get(self, _key: str) -> str | None:
            raise RedisConnectionError("redis connection refused")

    class _FakeHealthySession:
        def __init__(self) -> None:
            self._results = iter(
                [
                    _FakeExecResult(
                        [("total_tasks", 5), ("active_tasks", 3), ("completed_tasks", 2)],
                    ),
                    _FakeExecResult([("task.created", 2)]),
                    _FakeExecResult([(1, 1, 1)]),
                ],
            )

        async def execute(self, *_args: object, **_kwargs: object) -> _FakeExecResult:
            return next(self._results)

        async def scalar(self, *_args: object, **_kwargs: object) -> int:
            return 3600

    async def fake_admin() -> CurrentUser:
        return CurrentUser(
            user_id=1,
            role="admin",
            company_id=None,
            is_admin=True,
            raw_token="test-token",
        )

    async def fake_db_session() -> AsyncIterator[AsyncSession]:
        yield _FakeHealthySession()  # type: ignore[misc]

    had_engine = hasattr(real_app.state, "db_engine")
    prev_engine = getattr(real_app.state, "db_engine", None)
    had_redis = hasattr(real_app.state, "redis")
    prev_redis = getattr(real_app.state, "redis", None)

    real_app.state.db_engine = _FakeHealthyEngine()
    real_app.state.redis = _BrokenRedis()
    real_app.dependency_overrides[require_admin] = fake_admin
    real_app.dependency_overrides[get_db_session] = fake_db_session
    try:
        client = TestClient(real_app)

        resp_health = client.get("/api/analytics/health")
        assert resp_health.status_code == 200
        assert resp_health.json() == {"status": "degraded", "mysql": "ok", "redis": "error"}

        resp_summary = client.get("/api/analytics/system/summary")
        assert resp_summary.status_code == 200
        item = resp_summary.json()["item"]
        assert item["totalTasks"] == 5
        assert item["totalActions"] == 2
        assert item["avgDwellHuman"] == "1 hour"
    finally:
        real_app.dependency_overrides.clear()
        if had_engine:
            real_app.state.db_engine = prev_engine
        elif hasattr(real_app.state, "db_engine"):
            delattr(real_app.state, "db_engine")
        if had_redis:
            real_app.state.redis = prev_redis
        elif hasattr(real_app.state, "redis"):
            delattr(real_app.state, "redis")

    # Критичный для конкретного запроса сбой Redis (неперехваченный) отдаёт 503
    isolated_client = TestClient(_create_test_app())
    resp_503 = isolated_client.get("/redis-down")
    assert resp_503.status_code == 503
    assert resp_503.json() == {"error": {"code": 503, "message": "Redis service unavailable"}}


def test_auth_missing_user_returns_404_while_invalid_jwt_401_and_php_down_503(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Отсутствующий пользователь -> 404; невалидный/просроченный JWT -> 401; сбой PHP -> 503."""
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

    async def php_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users":
            pid = request.url.params.get("passportId")
            if pid == "998":
                return httpx.Response(404, json={"error": "Not found"})
            if pid == "503":
                return httpx.Response(500, json={"error": "PHP backend error"})
            return httpx.Response(200, json={"items": []})
        return httpx.Response(404, json={"error": "Not found"})

    async def override_php_client() -> AsyncIterator[PHPClient]:
        php_client = PHPClient(
            base_url="https://webserver",
            retry_backoff=0.01,
            verify_ssl=False,
            transport=httpx.MockTransport(php_handler),
        )
        await php_client.connect()
        try:
            yield php_client
        finally:
            await php_client.close()

    now = datetime.now(UTC)

    def make_headers(sub: str, *, exp_minutes: int = 10) -> dict[str, str]:
        token = jwt.encode(
            {
                "sub": sub,
                "aud": "taskflow",
                "client_id": "taskflow",
                "exp": now + timedelta(minutes=exp_minutes),
            },
            priv_pem,
            algorithm="RS256",
        )
        return {"Authorization": f"Bearer {token}"}

    real_app.dependency_overrides[get_php_client] = override_php_client
    try:
        client = TestClient(real_app)

        resp_invalid_jwt = client.get(
            "/api/analytics/system/summary",
            headers={"Authorization": "Bearer not-a-valid-jwt"},
        )
        assert resp_invalid_jwt.status_code == 401
        assert resp_invalid_jwt.json() == {
            "error": {"code": 401, "message": "Invalid authentication token"},
        }

        resp_expired = client.get(
            "/api/analytics/system/summary",
            headers=make_headers("999", exp_minutes=-5),
        )
        assert resp_expired.status_code == 401
        assert resp_expired.json() == {
            "error": {"code": 401, "message": "Token has expired"},
        }

        with caplog.at_level(logging.INFO):
            resp_empty_users = client.get(
                "/api/analytics/system/summary",
                headers=make_headers("999"),
            )
        assert resp_empty_users.status_code == 404
        assert resp_empty_users.json() == {
            "error": {"code": 404, "message": "User 999 not found"},
        }
        assert not any(rec.levelno >= logging.ERROR for rec in caplog.records)

        resp_php_404 = client.get(
            "/api/analytics/system/summary",
            headers=make_headers("998"),
        )
        assert resp_php_404.status_code == 404
        assert resp_php_404.json() == {
            "error": {"code": 404, "message": "User 998 not found"},
        }

        resp_php_503 = client.get(
            "/api/analytics/system/summary",
            headers=make_headers("503"),
        )
        assert resp_php_503.status_code == 503
        assert resp_php_503.json() == {
            "error": {"code": 503, "message": "Unable to resolve local user from PHP backend"},
        }
    finally:
        real_app.dependency_overrides.clear()


def test_real_app_openapi_schemas_and_error_responses() -> None:
    """Проверяет реальный OpenAPI /api/analytics/openapi.json и 404 на несуществующем пути."""
    real_app.openapi_schema = None
    client = TestClient(real_app)

    resp_openapi = client.get("/api/analytics/openapi.json")
    assert resp_openapi.status_code == 200
    spec = resp_openapi.json()
    schemas = spec["components"]["schemas"]

    for model_name in (
        "DwellTimeResponse",
        "ProjectKtuResponse",
        "CompanyMembersResponse",
        "SystemActionsResponse",
        "ErrorDto",
        "ErrorDetail",
    ):
        assert model_name in schemas
        assert "properties" in schemas[model_name]
        assert schemas[model_name].get("additionalProperties") is not True

    assert "items" in schemas["DwellTimeResponse"]["properties"]
    assert "_meta" not in schemas["DwellTimeResponse"]["properties"]
    assert "_meta" in schemas["SystemActionsResponse"]["properties"]
    assert "HTTPValidationError" not in schemas

    health_responses = spec["paths"]["/api/analytics/health"]["get"]["responses"]
    assert health_responses["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/HealthResponse",
    }
    assert health_responses["503"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/HealthResponse",
    }
    assert "401" not in health_responses

    actions_responses = spec["paths"]["/api/analytics/system/actions"]["get"]["responses"]
    assert actions_responses["422"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ErrorDto",
    }

    resp_401 = client.get("/api/analytics/system/summary")
    assert resp_401.status_code == 401
    assert resp_401.json() == {
        "error": {"code": 401, "message": "Missing or invalid Authorization header"},
    }

    resp_404 = client.get("/api/analytics/nonexistent-endpoint")
    assert resp_404.status_code == 404
    assert resp_404.json() == {"error": {"code": 404, "message": "Not Found"}}

    async def fake_admin() -> CurrentUser:
        return CurrentUser(
            user_id=1,
            role="admin",
            company_id=None,
            is_admin=True,
            raw_token="test-token",
        )

    real_app.dependency_overrides[require_admin] = fake_admin
    try:
        resp_bad_date = client.get(
            "/api/analytics/system/summary",
            params={"periodStart": "bad-date"},
        )
        assert resp_bad_date.status_code == 400
        assert resp_bad_date.json()["error"]["code"] == 400

        resp_mixed = client.get(
            "/api/analytics/system/actions",
            params={"limit": 101, "periodStart": "bad-date"},
        )
        assert resp_mixed.status_code == 400
        assert resp_mixed.json()["error"]["code"] == 400
        assert "100" not in resp_mixed.json()["error"]["message"]
        assert len(resp_mixed.json()["error"]["details"]["errors"]) == 2
    finally:
        real_app.dependency_overrides.clear()


def test_global_exception_handlers_formats(caplog: pytest.LogCaptureFixture) -> None:
    """Глобальные обработчики возвращают ErrorDto и 200 OK для пустых коллекций."""
    client = TestClient(_create_test_app())
    today = date.today()
    yesterday = (today - timedelta(days=1)).isoformat()
    tomorrow = (today + timedelta(days=1)).isoformat()

    resp_empty = client.get("/period", params={"periodStart": yesterday, "periodEnd": yesterday})
    assert resp_empty.status_code == 200
    assert resp_empty.json() == {"items": []}

    resp_snake = client.get("/period", params={"period_start": yesterday, "period_end": yesterday})
    assert resp_snake.status_code == 200
    assert resp_snake.json() == {"items": []}

    resp_conflict = client.get(
        "/period",
        params={"periodStart": yesterday, "period_start": today.isoformat()},
    )
    assert resp_conflict.status_code == 400
    assert resp_conflict.json()["error"]["code"] == 400

    resp_empty_meta = client.get("/empty-paginated")
    assert resp_empty_meta.status_code == 200
    assert resp_empty_meta.json() == {
        "items": [],
        "_meta": {"total": 0, "page": 1, "limit": 50, "pages": 0},
    }

    resp_order = client.get(
        "/period",
        params={"periodStart": today.isoformat(), "periodEnd": yesterday},
    )
    assert resp_order.status_code == 400
    assert resp_order.json() == {
        "error": {"code": 400, "message": "periodStart cannot be greater than periodEnd"},
    }

    resp_future_body = client.post("/period-body", json={"periodEnd": tomorrow})
    assert resp_future_body.status_code == 400
    assert resp_future_body.json()["error"]["code"] == 400
    assert resp_future_body.json()["error"]["message"] == "periodEnd cannot be in the future"

    resp_bad = client.get("/bad-request")
    assert resp_bad.status_code == 400
    assert resp_bad.json() == {
        "error": {
            "code": 400,
            "message": "Invalid filter combination",
            "details": {"field": "actionType"},
        },
    }

    resp_none_detail = client.get("/http-none-detail")
    assert resp_none_detail.status_code == 400
    assert resp_none_detail.json() == {"error": {"code": 400, "message": "HTTP error"}}

    with caplog.at_level(logging.INFO):
        resp_404 = client.get("/not-found/77")
    assert resp_404.status_code == 404
    assert resp_404.json() == {"error": {"code": 404, "message": "Project 77 not found"}}
    assert not any(rec.levelno >= logging.ERROR for rec in caplog.records)

    resp_422 = client.get("/pagination", params={"limit": 101})
    assert resp_422.status_code == 422
    body_422 = resp_422.json()
    assert body_422["error"]["code"] == 422
    assert body_422["error"]["message"] == "Validation error"
    assert "errors" in body_422["error"]["details"]

    resp_mixed = client.get("/pagination", params={"limit": 101, "periodStart": "bad-date"})
    assert resp_mixed.status_code == 400
    mixed_error = resp_mixed.json()["error"]
    assert mixed_error["code"] == 400
    assert "100" not in mixed_error["message"]
    assert len(mixed_error["details"]["errors"]) == 2

    resp_mysql = client.get("/mysql-down")
    assert resp_mysql.status_code == 503
    assert resp_mysql.json() == {"error": {"code": 503, "message": "MySQL service unavailable"}}

    for redis_url in ("/redis-down", "/redis-unavailable"):
        resp_redis = client.get(redis_url)
        assert resp_redis.status_code == 503
        assert resp_redis.json() == {
            "error": {"code": 503, "message": "Redis service unavailable"},
        }

    resp_503 = client.get("/service-unavailable")
    assert resp_503.status_code == 503
    assert resp_503.json() == {"error": {"code": 503, "message": "Backend unavailable"}}


def test_unhandled_500_respects_prod_and_dev_debug_levels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """В prod и при DEBUG=false 500 не раскрывает детали; в dev поддерживает DEBUG_LVL=1/2/3."""
    client = TestClient(_create_test_app(), raise_server_exceptions=False)
    boom_url = "/boom?token=query-secret&api_key=query-key&page=1"
    req_headers = {
        "Authorization": "Bearer secret-jwt",
        "Cookie": "sid=abc",
        "X-Access-Token": "access-secret-123",
        "X-Auth-Token": "auth-secret-456",
        "X-API-Key": "api-key-789",
        "X-Session-Id": "sess-000",
        "Proxy-Authorization": "Basic dXNlcjpwYXNz",
        "X-Test": "ok",
    }
    req_body = {"username": "alice", "password": "secret", "access_token": "tok123"}

    for prod_env in ("prod", "production"):
        monkeypatch.setenv("APP_ENV", prod_env)
        monkeypatch.setenv("DEBUG", "true")
        monkeypatch.setenv("DEBUG_LVL", "3")
        resp_prod = client.post(boom_url, headers=req_headers, json=req_body)
        assert resp_prod.status_code == 500
        assert resp_prod.json() == {"error": {"code": 500, "message": "Internal server error"}}

    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("DEBUG", "false")
    monkeypatch.setenv("DEBUG_LVL", "3")
    resp_dev_off = client.post(boom_url, headers=req_headers, json=req_body)
    assert resp_dev_off.status_code == 500
    assert resp_dev_off.json() == {"error": {"code": 500, "message": "Internal server error"}}

    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("DEBUG", "true")
    monkeypatch.setenv("DEBUG_LVL", "1")
    resp_lvl1 = client.post(boom_url, headers=req_headers, json=req_body)
    assert resp_lvl1.status_code == 500
    lvl1_details = resp_lvl1.json()["error"]["details"]
    assert isinstance(lvl1_details["trace"], list)
    assert "request" not in lvl1_details
    assert all("args" not in frame for frame in lvl1_details["trace"])

    monkeypatch.setenv("DEBUG_LVL", "2")
    resp_lvl2 = client.post(boom_url, headers=req_headers, json=req_body)
    assert resp_lvl2.status_code == 500
    lvl2_req = resp_lvl2.json()["error"]["details"]["request"]
    assert lvl2_req["method"] == "POST"
    assert lvl2_req["url"] == "http://testserver/boom"
    assert "?" not in lvl2_req["url"]
    assert lvl2_req["headers"]["authorization"] == "[REDACTED]"
    assert lvl2_req["headers"]["cookie"] == "[REDACTED]"
    assert lvl2_req["headers"]["x-access-token"] == "[REDACTED]"
    assert lvl2_req["headers"]["x-auth-token"] == "[REDACTED]"
    assert lvl2_req["headers"]["x-api-key"] == "[REDACTED]"
    assert lvl2_req["headers"]["x-session-id"] == "[REDACTED]"
    assert lvl2_req["headers"]["proxy-authorization"] == "[REDACTED]"
    assert lvl2_req["headers"]["x-test"] == "ok"
    for leaked_secret in (
        "query-secret",
        "query-key",
        "secret-jwt",
        "access-secret-123",
        "auth-secret-456",
        "api-key-789",
        "sess-000",
        "dXNlcjpwYXNz",
    ):
        assert leaked_secret not in resp_lvl2.text
    parsed_body = json.loads(lvl2_req["body"])
    assert parsed_body == {
        "username": "alice",
        "password": "[REDACTED]",
        "access_token": "[REDACTED]",
    }

    monkeypatch.setenv("DEBUG_LVL", "3")
    resp_lvl3 = client.post(boom_url, headers=req_headers, json=req_body)
    assert resp_lvl3.status_code == 500
    lvl3_trace = resp_lvl3.json()["error"]["details"]["trace"]
    target_frames = [f for f in lvl3_trace if f["function"] == "_raise_with_args"]
    assert len(target_frames) == 1
    frame_args = target_frames[0]["args"]
    assert frame_args["raw_token"] == "[REDACTED]"
    assert frame_args["label"].endswith("...")
    assert len(frame_args["label"]) == 103
    assert frame_args["payload"] == "list(3)"
