"""QA-02: HTTP contract and the PHP-shaped event-to-API pipeline."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import uuid
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import httpx
import jwt
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import delete, select

from app.api.dependencies import get_php_client
from app.api.routers import admin
from app.config import settings
from app.infrastructure.db import (
    ActionLogModel,
    AnalyticsSummaryModel,
    TaskDwellTimeModel,
    UserTaskLoadModel,
    async_session_factory,
    engine,
)
from app.infrastructure.php_client import PHPClient
from app.infrastructure.redis_client import RedisClient
from app.main import app
from app.orchestration.event_processor import build_default_event_processor
from app.worker import AnalyticsWorker


def _ids() -> dict[str, int]:
    # Every test invocation uses an independent namespace, including parametrized cases.
    base = 1_000_000 + uuid.uuid4().int % 100_000_000
    return {
        "user": base + 1,
        "assignee": base + 2,
        "project": base + 3,
        "board": base + 4,
        "company": base + 5,
        "task": base + 6,
        "todo": base + 7,
        "done": base + 8,
        "missing": base + 9,
        "passport": base + 10,
    }


def _admin_headers(monkeypatch: pytest.MonkeyPatch, passport: int) -> dict[str, str]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    monkeypatch.setenv("JWT_ALGORITHM", "RS256")
    monkeypatch.setenv("JWT_PUBLIC_KEY", public_pem.decode())
    monkeypatch.setenv("OAUTH2_CLIENT_ID", "taskflow")
    token = jwt.encode(
        {
            "sub": str(passport),
            "aud": "taskflow",
            "client_id": "taskflow",
            "role": "admin",
            "exp": dt.datetime.now(dt.UTC) + dt.timedelta(minutes=15),
        },
        private_pem,
        algorithm="RS256",
    )
    return {"Authorization": f"Bearer {token}"}


def _php_handler(ids: dict[str, int]) -> httpx.MockTransport:
    user = {"id": ids["user"], "passport_id": ids["passport"], "roles": []}
    assignee = {"id": ids["assignee"], "passport_id": ids["passport"] + 1, "roles": []}

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/users":
            passport = request.url.params.get("passportId")
            found = user if passport == str(ids["passport"]) else None
            return httpx.Response(200, json={"items": [found] if found else []})
        if path == f"/users/{ids['user']}":
            return httpx.Response(200, json={"item": user})
        if path == f"/users/{ids['assignee']}":
            return httpx.Response(200, json={"item": assignee})
        if path == f"/project/{ids['project']}":
            return httpx.Response(200, json={"item": {"id": ids["project"], "name": "QA project"}})
        if path == f"/project/{ids['project']}/member":
            return httpx.Response(
                200,
                json={"items": [{"userId": ids["user"]}, {"userId": ids["assignee"]}]},
            )
        if path == f"/project/{ids['project']}/board":
            return httpx.Response(
                200,
                json={"items": [{"id": ids["board"], "projectId": ids["project"]}]},
            )
        if path == f"/board/{ids['board']}":
            return httpx.Response(
                200,
                json={"item": {"id": ids["board"], "projectId": ids["project"]}},
            )
        if path == f"/board/{ids['board']}/column":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": ids["todo"], "name": "To Do", "isFinal": False},
                        {"id": ids["done"], "name": "Done", "isFinal": True},
                    ]
                },
            )
        if path == f"/company/{ids['company']}":
            return httpx.Response(
                200,
                json={"item": {"id": ids["company"], "name": "QA company", "ownerId": ids["user"]}},
            )
        if path == f"/company/{ids['company']}/member":
            return httpx.Response(
                200,
                json={"items": [{"userId": ids["user"], "role": "owner"}]},
            )
        if path == "/task-priority":
            return httpx.Response(200, json={"items": []})
        if path == "/task" and request.url.params.get("boardId") == str(ids["board"]):
            return httpx.Response(200, json={"items": []})
        return httpx.Response(404, json={"error": "Not found"})

    return httpx.MockTransport(handler)


@pytest_asyncio.fixture
async def api_context(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[dict[str, int], dict[str, str]]]:
    await engine.dispose()
    ids = _ids()
    headers = _admin_headers(monkeypatch, ids["passport"])
    transport = _php_handler(ids)

    async def php_override() -> AsyncIterator[PHPClient]:
        client = PHPClient(base_url="http://php-test", transport=transport)
        await client.connect()
        try:
            yield client
        finally:
            await client.close()

    app.dependency_overrides[get_php_client] = php_override
    app.state.db_engine = engine
    app.state.redis = None
    try:
        yield ids, headers
    finally:
        app.dependency_overrides.clear()
        del app.state.db_engine
        del app.state.redis
        await engine.dispose()


GET_ENDPOINTS = (
    ("/users/{user}/summary", "item"),
    ("/users/{user}/actions", "items"),
    ("/users/{user}/task-load", "item"),
    ("/users/{user}/projects", "item"),
    ("/users/{user}/companies", "item"),
    ("/projects/{project}/summary", "item"),
    ("/projects/{project}/dwell-time", "items"),
    ("/projects/{project}/ktu", "items"),
    ("/companies/{company}/summary", "item"),
    ("/companies/{company}/members", "items"),
    ("/boards/{board}/summary", "item"),
    ("/boards/{board}/dwell-time", "items"),
    ("/system/summary", "item"),
    ("/system/actions", "items"),
    ("/ktu/projects/{project}", "items"),
    ("/ktu/users/{user}", "items"),
)


def _url(path: str, ids: dict[str, int]) -> str:
    return "/api/analytics" + path.format(**ids)


@pytest.mark.asyncio
@pytest.mark.parametrize("path,wrapper", GET_ENDPOINTS)
async def test_all_get_endpoints_empty_period_and_invalid_period(
    api_context: tuple[dict[str, int], dict[str, str]], path: str, wrapper: str
) -> None:
    ids, headers = api_context
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        empty = await client.get(
            _url(path, ids),
            headers=headers,
            params={"periodStart": "2022-04-04", "periodEnd": "2022-04-05"},
        )
        assert empty.status_code == 200, (path, empty.text)
        assert wrapper in empty.json()
        data = empty.json()[wrapper]
        if isinstance(data, dict):
            assert data.get("totalTasks", 0) == 0
            assert data.get("totalActions", 0) == 0
        else:
            assert all(item.get("totalActions", 0) == 0 for item in data)

        invalid = await client.get(
            _url(path, ids),
            headers=headers,
            params={"periodStart": "2022-05-06", "periodEnd": "2022-05-05"},
        )
        assert invalid.status_code == 400, (path, invalid.text)
        assert "error" in invalid.json()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        path
        for path, _ in GET_ENDPOINTS
        if "{user}" in path or "{project}" in path or "{board}" in path or "{company}" in path
    ],
)
async def test_missing_entity_returns_404(
    api_context: tuple[dict[str, int], dict[str, str]], path: str
) -> None:
    ids, headers = api_context
    missing_ids = dict(ids)
    for kind in ("user", "project", "board", "company"):
        missing_ids[kind] = ids["missing"]
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(_url(path, missing_ids), headers=headers)
    assert response.status_code == 404, (path, response.text)
    assert "error" in response.json()


@pytest.mark.asyncio
async def test_rebuild_endpoint_accepts_request_and_rejects_missing_project(
    api_context: tuple[dict[str, int], dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    ids, headers = api_context
    run_rebuild = AsyncMock()
    monkeypatch.setattr(admin, "run_rebuild_task", run_rebuild)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        accepted = await client.post("/api/analytics/rebuild", headers=headers, json={})
        missing = await client.post(
            "/api/analytics/rebuild", headers=headers, json={"projectId": ids["missing"]}
        )
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["item"]["status"] == "accepted"
    run_rebuild.assert_awaited_once()
    assert missing.status_code == 404, missing.text
    assert "error" in missing.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [1, 2])
async def test_php_event_redis_worker_mysql_api_pipeline(
    api_context: tuple[dict[str, int], dict[str, str]], case: int
) -> None:
    ids, headers = api_context
    when = dt.datetime(2024 + case, 7, 11 + case, 10, 15)
    stream = f"test:qa02:{uuid.uuid4().hex}"
    group = f"qa02-{uuid.uuid4().hex}"
    redis_url = os.getenv("REDIS_URL", settings.redis_url)
    producer = RedisClient(redis_url, stream_name=stream, consumer_group=group)
    consumer = RedisClient(redis_url, stream_name=stream, consumer_group=group)
    php = PHPClient(base_url="http://php-test", transport=_php_handler(ids))
    worker = AnalyticsWorker(
        redis_client=consumer,
        event_processor=build_default_event_processor(engine, php_client=php),
        consumer_name=f"qa02-{case}",
        block_ms=50,
        base_backoff=0.05,
        max_backoff=0.1,
    )
    worker_task: asyncio.Task[None] | None = None
    await php.connect()
    await producer.connect()
    try:
        async with async_session_factory() as session:
            log = ActionLogModel(
                user_id=ids["user"],
                action_type="TaskCreated",
                entity_type="Task",
                entity_id=ids["task"],
                project_id=ids["project"],
                board_id=ids["board"],
                company_id=ids["company"],
                metadata_={"column_id": ids["todo"], "assignedTo": ids["assignee"]},
                created_at=when,
            )
            session.add(log)
            await session.commit()
            log_id = log.id

        await producer.ensure_consumer_group()
        # These are the fields passed by TaskAnalyticsListener to RedisEventPublisher.
        metadata = {"column_id": ids["todo"], "assignedTo": ids["assignee"]}
        event = {
            "action_log_id": log_id,
            "action_type": "TaskCreated",
            "entity_type": "Task",
            "entity_id": ids["task"],
            "user_id": ids["user"],
            "project_id": ids["project"],
            "board_id": ids["board"],
            "company_id": ids["company"],
            "metadata": metadata,
            "created_at": when.isoformat(sep=" "),
        }
        publisher_url = os.getenv("QA_PHP_PUBLISHER_URL")
        if publisher_url:
            async with httpx.AsyncClient(timeout=10) as php_emitter:
                published = await php_emitter.post(
                    publisher_url, json={"stream": stream, "event": event}
                )
            assert published.status_code == 200, published.text
            message_id = published.json()["message_id"]
        else:
            # The standard Python-only suite exercises the same PHP wire format.
            envelope = {
                **event,
                "event_id": str(uuid.uuid4()),
                "event_type": event["action_type"],
                "payload": metadata,
                "occurred_at": event["created_at"],
            }
            message_id = await producer._get_client().xadd(stream, {"data": json.dumps(envelope)})
        raw_event = await producer._get_client().xrange(stream, message_id, message_id)
        assert len(raw_event) == 1
        published_event = json.loads(raw_event[0][1]["data"])
        assert published_event["event_type"] == "TaskCreated"
        assert published_event["payload"] == metadata
        assert published_event["occurred_at"] == event["created_at"]
        worker_task = asyncio.create_task(worker.run())

        deadline = asyncio.get_running_loop().time() + 15
        while asyncio.get_running_loop().time() < deadline:
            async with async_session_factory() as session:
                loads = (
                    (
                        await session.execute(
                            select(UserTaskLoadModel).where(
                                UserTaskLoadModel.user_id == ids["assignee"],
                                UserTaskLoadModel.project_id == ids["project"],
                                UserTaskLoadModel.date == when.date(),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                if loads and loads[0].total_tasks == 1:
                    break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("Worker did not persist PHP-shaped event within 15 seconds")

        worker.request_shutdown()
        await asyncio.wait_for(worker_task, timeout=5)
        worker_task = None
        assert (await producer._get_client().xpending(stream, group))["pending"] == 0
        assert await producer._get_client().xack(stream, group, message_id) == 0

        async with async_session_factory() as session:
            dwell = (
                (
                    await session.execute(
                        select(TaskDwellTimeModel).where(TaskDwellTimeModel.task_id == ids["task"])
                    )
                )
                .scalars()
                .all()
            )
            creator_load = (
                (
                    await session.execute(
                        select(UserTaskLoadModel).where(
                            UserTaskLoadModel.user_id == ids["user"],
                            UserTaskLoadModel.project_id == ids["project"],
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert len(dwell) == 1 and dwell[0].column_id == ids["todo"]
        assert creator_load == []

        transport = httpx.ASGITransport(app=app)
        period = {"periodStart": when.date().isoformat(), "periodEnd": when.date().isoformat()}
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            summary = await client.get(
                _url("/projects/{project}/summary", ids), headers=headers, params=period
            )
            load = await client.get(
                _url("/users/{assignee}/task-load", ids), headers=headers, params=period
            )
            actions = await client.get(
                _url("/users/{user}/actions", ids), headers=headers, params=period
            )
        assert summary.status_code == 200, summary.text
        assert summary.json()["item"]["totalTasks"] == 1
        assert load.status_code == 200, load.text
        assert load.json()["item"]["current"]["total"] == 1
        assert actions.status_code == 200, actions.text
        assert [row["id"] for row in actions.json()["items"]] == [log_id]
    finally:
        if worker_task is not None and not worker_task.done():
            worker.request_shutdown()
            await asyncio.wait_for(worker_task, timeout=5)
        async with async_session_factory() as session:
            await session.execute(
                delete(TaskDwellTimeModel).where(TaskDwellTimeModel.task_id == ids["task"])
            )
            await session.execute(
                delete(UserTaskLoadModel).where(
                    UserTaskLoadModel.user_id.in_([ids["user"], ids["assignee"]])
                )
            )
            await session.execute(
                delete(AnalyticsSummaryModel).where(
                    AnalyticsSummaryModel.scope_id.in_(
                        [ids["user"], ids["assignee"], ids["project"], ids["board"], ids["company"]]
                    )
                )
            )
            await session.execute(
                delete(ActionLogModel).where(
                    ActionLogModel.user_id == ids["user"], ActionLogModel.entity_id == ids["task"]
                )
            )
            await session.commit()
        await producer._get_client().delete(stream)
        await producer.close()
        await php.close()


@pytest.mark.asyncio
async def test_empty_php_metadata_in_action_endpoints(api_context) -> None:
    ids, headers = api_context
    values = [[], {"columnId": 47}, None]
    async with async_session_factory() as session:
        logs = [
            ActionLogModel(
                user_id=ids["user"],
                action_type="ProjectCreated",
                entity_type="Project",
                entity_id=ids["project"] + index,
                project_id=ids["project"],
                metadata_=value,
                created_at=dt.datetime(2025, 6, 12, 10, index),
            )
            for index, value in enumerate(values)
        ]
        session.add_all(logs)
        await session.commit()
        log_ids = [log.id for log in logs]
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for path, params in [
                (f"/api/analytics/users/{ids['user']}/actions", {}),
                ("/api/analytics/system/actions", {"userId": ids["user"]}),
            ]:
                response = await client.get(path, headers=headers, params=params)
                assert response.status_code == 200, response.text
                items = {item["id"]: item["metadata"] for item in response.json()["items"]}
                assert [items[key] for key in log_ids] == [{}, {"columnId": 47}, None]
    finally:
        from sqlalchemy import delete

        async with async_session_factory() as session:
            await session.execute(delete(ActionLogModel).where(ActionLogModel.id.in_(log_ids)))
            await session.commit()
