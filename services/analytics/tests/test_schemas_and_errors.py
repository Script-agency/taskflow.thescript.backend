from __future__ import annotations

import json
import logging
from datetime import date, timedelta

import pytest
from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.testclient import TestClient
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.exc import OperationalError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.dependencies import CurrentUser, get_period_params, require_admin
from app.api.exception_handlers import (
    BadRequestError,
    EntityNotFoundError,
    ServiceUnavailableError,
    register_exception_handlers,
)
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
    """Невалидная ANALYTICS_TIMEZONE не роняет сервис с 500, а откатывается на local date."""
    monkeypatch.setenv("ANALYTICS_TIMEZONE", "UTC")
    assert isinstance(get_current_analytics_date(), date)

    monkeypatch.setenv("ANALYTICS_TIMEZONE", "Invalid/Timezone_Name")
    with caplog.at_level(logging.WARNING):
        fallback_date = get_current_analytics_date()
    assert fallback_date == date.today()
    assert any("ANALYTICS_TIMEZONE" in rec.message for rec in caplog.records)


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
    req_headers = {"Authorization": "Bearer secret-jwt", "Cookie": "sid=abc", "X-Test": "ok"}
    req_body = {"username": "alice", "password": "secret", "access_token": "tok123"}

    for prod_env in ("prod", "production"):
        monkeypatch.setenv("APP_ENV", prod_env)
        monkeypatch.setenv("DEBUG", "true")
        monkeypatch.setenv("DEBUG_LVL", "3")
        resp_prod = client.post("/boom", headers=req_headers, json=req_body)
        assert resp_prod.status_code == 500
        assert resp_prod.json() == {"error": {"code": 500, "message": "Internal server error"}}

    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("DEBUG", "false")
    monkeypatch.setenv("DEBUG_LVL", "3")
    resp_dev_off = client.post("/boom", headers=req_headers, json=req_body)
    assert resp_dev_off.status_code == 500
    assert resp_dev_off.json() == {"error": {"code": 500, "message": "Internal server error"}}

    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("DEBUG", "true")
    monkeypatch.setenv("DEBUG_LVL", "1")
    resp_lvl1 = client.post("/boom", headers=req_headers, json=req_body)
    assert resp_lvl1.status_code == 500
    lvl1_details = resp_lvl1.json()["error"]["details"]
    assert isinstance(lvl1_details["trace"], list)
    assert "request" not in lvl1_details
    assert all("args" not in frame for frame in lvl1_details["trace"])

    monkeypatch.setenv("DEBUG_LVL", "2")
    resp_lvl2 = client.post("/boom", headers=req_headers, json=req_body)
    assert resp_lvl2.status_code == 500
    lvl2_req = resp_lvl2.json()["error"]["details"]["request"]
    assert lvl2_req["method"] == "POST"
    assert lvl2_req["headers"]["authorization"] == "[REDACTED]"
    assert lvl2_req["headers"]["cookie"] == "[REDACTED]"
    assert lvl2_req["headers"]["x-test"] == "ok"
    parsed_body = json.loads(lvl2_req["body"])
    assert parsed_body == {
        "username": "alice",
        "password": "[REDACTED]",
        "access_token": "[REDACTED]",
    }

    monkeypatch.setenv("DEBUG_LVL", "3")
    resp_lvl3 = client.post("/boom", headers=req_headers, json=req_body)
    assert resp_lvl3.status_code == 500
    lvl3_trace = resp_lvl3.json()["error"]["details"]["trace"]
    target_frames = [f for f in lvl3_trace if f["function"] == "_raise_with_args"]
    assert len(target_frames) == 1
    frame_args = target_frames[0]["args"]
    assert frame_args["raw_token"] == "[REDACTED]"
    assert frame_args["label"].endswith("...")
    assert len(frame_args["label"]) == 103
    assert frame_args["payload"] == "list(3)"
