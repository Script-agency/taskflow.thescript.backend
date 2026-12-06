import asyncio
import os
import uuid

import pytest

from app.infrastructure.redis_client import RedisClient, RedisUnavailableError

REDIS_URL = os.getenv("REDIS_URL", "redis://cache:6379/0")


@pytest.mark.asyncio
async def test_cache_set_get_and_invalidate():
    client = RedisClient(REDIS_URL, default_cache_ttl=60)
    await client.connect()
    prefix = f"test:snapshot:{uuid.uuid4().hex}"
    key1 = f"{prefix}:daily"
    key2 = f"{prefix}:weekly"

    try:
        await client.set_cache(key1, {"tasks_done": 42}, ttl=30)
        await client.set_cache(key2, {"tasks_done": 150}, ttl=30)

        assert await client.get_cache(key1) == {"tasks_done": 42}

        deleted = await client.invalidate_cache(key1)
        assert deleted == 1
        assert await client.get_cache(key1) is None

        deleted_pattern = await client.invalidate_by_pattern(f"{prefix}:*")
        assert deleted_pattern == 1
        assert await client.get_cache(key2) is None
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_at_least_once_delivery_after_worker_crash():
    stream = f"test:events:{uuid.uuid4().hex}"
    client = RedisClient(REDIS_URL, stream_name=stream, consumer_group="test-group")
    await client.connect()

    try:
        await client.ensure_consumer_group()
        msg_id = await client.publish_event({"event": "task_closed", "task_id": 101})

        # Воркер 1 читает сообщение и "падает" (не вызывает ack_event)
        events = await client.read_events(consumer_name="worker-1", count=1, block_ms=500)
        assert len(events) == 1
        assert events[0].message_id == msg_id
        assert events[0].payload["task_id"] == 101

        # Ждём чуть-чуть, чтобы истёк min_idle_time_ms, и воркер 2 забирает зависшее сообщение
        await asyncio.sleep(0.05)
        reclaimed = await client.reclaim_stale_events(
            consumer_name="worker-2",
            min_idle_time_ms=10,
            count=1,
        )
        assert len(reclaimed) == 1
        assert reclaimed[0].message_id == msg_id

        # Воркер 2 успешно подтверждает обработку
        acked = await client.ack_event(reclaimed[0].message_id)
        assert acked == 1

        # Повторный reclaim больше ничего не возвращает
        await asyncio.sleep(0.05)
        assert await client.reclaim_stale_events("worker-2", min_idle_time_ms=10) == []
    finally:
        await client._get_client().delete(stream)
        await client.close()


@pytest.mark.asyncio
async def test_redis_unavailable_raises_typed_exception():
    bad_client = RedisClient("redis://127.0.0.1:6399/0")
    with pytest.raises(RedisUnavailableError):
        await bad_client.connect()
