import asyncio
import os
import uuid

import pytest

from app.infrastructure.redis_client import RedisClient, RedisUnavailableError
from app.orchestration.event_processor import EventProcessor
from app.worker import AnalyticsWorker

REDIS_URL = os.getenv("REDIS_URL", "redis://cache:6379/0")


@pytest.mark.asyncio
async def test_event_processor_routes_to_calculators():
    called: list[str] = []

    async def make_handler(name: str):
        async def handler(_payload: dict):
            called.append(name)

        return handler

    processor = EventProcessor(
        calculators={
            "dwell_time": await make_handler("dwell_time"),
            "task_load": await make_handler("task_load"),
            "ktu": await make_handler("ktu"),
            "summary": await make_handler("summary"),
        }
    )

    executed = await processor.process_event({"event_type": "task_completed", "task_id": 1})
    assert executed == ["dwell_time", "task_load", "ktu", "summary"]
    assert called == ["dwell_time", "task_load", "ktu", "summary"]


@pytest.mark.asyncio
async def test_worker_handles_invalid_json_and_graceful_shutdown():
    stream = f"test:worker:{uuid.uuid4().hex}"
    client = RedisClient(REDIS_URL, stream_name=stream, consumer_group="test-workers")
    await client.connect()
    await client.ensure_consumer_group()

    processed: list[int] = []

    async def summary_handler(payload: dict):
        processed.append(payload["task_id"])

    processor = EventProcessor(calculators={"summary": summary_handler})
    worker = AnalyticsWorker(
        redis_client=client,
        event_processor=processor,
        consumer_name="test-worker-1",
        block_ms=200,
    )

    try:
        raw_redis = client._get_client()
        await raw_redis.xadd(stream, {"data": "{invalid-json"})
        await client.publish_event({"event_type": "task_created", "task_id": 77})

        task = asyncio.create_task(worker.run())
        await asyncio.sleep(0.4)
        worker.request_shutdown()
        await asyncio.wait_for(task, timeout=3.0)

        assert processed == [77]
    finally:
        cleanup_client = RedisClient(REDIS_URL, stream_name=stream)
        await cleanup_client.connect()
        await cleanup_client._get_client().delete(stream)
        await cleanup_client.close()


@pytest.mark.asyncio
async def test_worker_backoff_on_unavailable_redis():
    bad_client = RedisClient("redis://127.0.0.1:6399/0")
    processor = EventProcessor()
    worker = AnalyticsWorker(
        redis_client=bad_client,
        event_processor=processor,
        base_backoff=0.05,
        max_backoff=0.1,
    )

    task = asyncio.create_task(worker.run())
    await asyncio.sleep(0.12)
    worker.request_shutdown()
    await asyncio.wait_for(task, timeout=2.0)