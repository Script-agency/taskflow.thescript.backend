import asyncio
import logging
import os
import signal
import uuid
from unittest.mock import AsyncMock

import pytest

from app.infrastructure.redis_client import RedisClient, StreamEvent
from app.orchestration.event_processor import (
    EventProcessor,
    HandlerNotRegisteredError,
    UnroutableEventError,
    build_default_event_processor,
)
from app.worker import AnalyticsWorker

REDIS_URL = os.getenv("REDIS_URL", "redis://cache:6379/0")


@pytest.mark.asyncio
async def test_event_processor_routing_and_strict_unhandled_checks():
    processor = EventProcessor()
    calls: list[tuple[str, int]] = []

    def stub(name: str):
        async def _run(payload: dict) -> None:
            calls.append((name, int(payload["task_id"])))

        return _run

    processor.register_calculator("dwell_time", stub("dwell_time"))
    processor.register_calculator("task_load", stub("task_load"))
    processor.register_calculator("summary", stub("summary"))

    executed = await processor.process_event({"event_type": "task_moved", "task_id": 7})
    assert executed == ["dwell_time", "task_load", "summary"]
    assert calls == [("dwell_time", 7), ("task_load", 7), ("summary", 7)]

    # ktu is not registered -> must raise so worker will NOT ack
    with pytest.raises(HandlerNotRegisteredError):
        await processor.process_event({"event_type": "comment_added", "task_id": 7})

    # Unknown event type -> must raise so worker will NOT ack
    with pytest.raises(UnroutableEventError):
        await processor.process_event({"event_type": "unknown_event", "task_id": 7})


@pytest.mark.asyncio
async def test_worker_reclaim_retry_and_ack_only_after_success(caplog):
    caplog.set_level(logging.WARNING)
    redis_mock = AsyncMock()
    processor = EventProcessor()
    executed: list[tuple[str, int]] = []
    attempts: dict[int, int] = {}

    def make_handler(calc_name: str):
        async def _handler(payload: dict) -> None:
            task_id = int(payload["task_id"])
            if calc_name == "task_load" and payload.get("flaky"):
                attempts[task_id] = attempts.get(task_id, 0) + 1
                if attempts[task_id] == 1:
                    raise ValueError("Transient handler failure")
            executed.append((calc_name, task_id))

        return _handler

    processor.register_calculator("task_load", make_handler("task_load"))
    processor.register_calculator("summary", make_handler("summary"))

    worker = AnalyticsWorker(
        redis_client=redis_mock,
        event_processor=processor,
        base_backoff=0.01,
        max_backoff=0.02,
    )

    stale_event = StreamEvent(
        message_id="1-0",
        payload={"event_type": "task_created", "task_id": 10},
    )
    bad_json_event = StreamEvent(
        message_id="2-0",
        payload={"__invalid_json__": True, "raw": "{broken"},
    )
    flaky_event = StreamEvent(
        message_id="3-0",
        payload={"event_type": "task_created", "task_id": 20, "flaky": True},
    )
    unhandled_event = StreamEvent(
        message_id="4-0",
        payload={"event_type": "comment_added", "task_id": 30},
    )

    # Iteration 1: reclaim stale (1-0 -> ack), read bad JSON (2-0 -> log+ack) & flaky (3-0 -> fail)
    # Iteration 2: reclaim flaky (3-0 -> retry succeeds -> ack), read unhandled (4-0 -> fail)
    redis_mock.reclaim_stale_events.side_effect = [[stale_event], [flaky_event], []]
    redis_mock.read_events.side_effect = [[bad_json_event, flaky_event], [unhandled_event]]

    sleep_calls = 0

    async def stop_after_second_error(_seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls >= 2:
            worker.request_shutdown()

    worker._sleep_or_stop = stop_after_second_error  # type: ignore[method-assign]

    await worker.run()

    assert executed == [
        ("task_load", 10),
        ("summary", 10),
        ("task_load", 20),
        ("summary", 20),
    ]
    acked = [call.args[0] for call in redis_mock.ack_event.call_args_list]
    assert acked == ["1-0", "2-0", "3-0"]
    assert "4-0" not in acked
    assert "Invalid JSON in stream message 2-0" in caplog.text


@pytest.mark.asyncio
async def test_worker_does_not_ack_when_processor_executes_nothing():
    redis_mock = AsyncMock()
    processor_mock = AsyncMock()
    processor_mock.process_event.return_value = []

    worker = AnalyticsWorker(
        redis_client=redis_mock,
        event_processor=processor_mock,
        base_backoff=0.01,
        max_backoff=0.02,
    )
    event = StreamEvent(message_id="9-0", payload={"event_type": "task_created", "task_id": 1})
    redis_mock.reclaim_stale_events.return_value = []
    redis_mock.read_events.return_value = [event]

    async def stop_on_sleep(_seconds: float) -> None:
        worker.request_shutdown()

    worker._sleep_or_stop = stop_on_sleep  # type: ignore[method-assign]

    await worker.run()

    redis_mock.ack_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_worker_graceful_shutdown_on_sigterm():
    redis_mock = AsyncMock()
    processor = EventProcessor()
    started = asyncio.Event()
    finished = asyncio.Event()

    async def slow_handler(_payload: dict) -> None:
        started.set()
        await asyncio.sleep(0.05)
        finished.set()

    processor.register_calculator("task_load", slow_handler)
    processor.register_calculator("summary", AsyncMock())

    worker = AnalyticsWorker(
        redis_client=redis_mock,
        event_processor=processor,
        block_ms=50,
    )
    event = StreamEvent(message_id="10-0", payload={"event_type": "task_created", "task_id": 55})
    redis_mock.reclaim_stale_events.return_value = []
    redis_mock.read_events.side_effect = [[event], []]

    task = asyncio.create_task(worker.run())
    await asyncio.wait_for(started.wait(), timeout=2.0)

    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(task, timeout=2.0)

    assert finished.is_set()
    redis_mock.ack_event.assert_awaited_once_with("10-0")
    redis_mock.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_worker_end_to_end_with_real_redis_stubs_and_sigterm(caplog):
    caplog.set_level(logging.WARNING)
    stream = f"test:worker:{uuid.uuid4().hex}"
    group = "test-worker-group"

    seed_client = RedisClient(REDIS_URL, stream_name=stream, consumer_group=group)
    worker_client = RedisClient(REDIS_URL, stream_name=stream, consumer_group=group)

    processed: list[int] = []
    fail_once_done = False
    all_done = asyncio.Event()

    async def stub_load(payload: dict) -> None:
        nonlocal fail_once_done
        task_id = int(payload["task_id"])
        if task_id == 202 and not fail_once_done:
            fail_once_done = True
            raise RuntimeError("Simulated transient failure")
        processed.append(task_id)
        if set(processed) >= {101, 202}:
            all_done.set()

    async def stub_summary(_payload: dict) -> None:
        return None

    processor = EventProcessor()
    processor.register_calculator("task_load", stub_load)
    processor.register_calculator("summary", stub_summary)

    await seed_client.connect()
    try:
        await seed_client.ensure_consumer_group()

        # 1. Stale message left unacked by a crashed worker
        await seed_client.publish_event({"event_type": "task_created", "task_id": 101})
        stale = await seed_client.read_events(consumer_name="crashed-worker", count=1, block_ms=200)
        assert len(stale) == 1

        # 2. Invalid JSON raw message
        await seed_client._get_client().xadd(stream, {"data": "{not-valid-json"})

        # 3. Event that fails once and succeeds on retry
        await seed_client.publish_event({"event_type": "task_created", "task_id": 202})

        await asyncio.sleep(0.05)

        worker = AnalyticsWorker(
            redis_client=worker_client,
            event_processor=processor,
            consumer_name="live-worker",
            batch_size=5,
            block_ms=50,
            reclaim_idle_ms=10,
            base_backoff=0.03,
            max_backoff=0.05,
        )

        worker_task = asyncio.create_task(worker.run())
        await asyncio.wait_for(all_done.wait(), timeout=5.0)
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(worker_task, timeout=3.0)

        assert sorted(processed) == [101, 202]
        assert "Invalid JSON in stream message" in caplog.text

        pending_info = await seed_client._get_client().xpending(stream, group)
        assert pending_info["pending"] == 0
    finally:
        await seed_client._get_client().delete(stream)
        await seed_client.close()


def test_default_processor_registers_only_available_handlers():
    dummy_engine = AsyncMock()
    processor = build_default_event_processor(dummy_engine)
    assert set(processor.registered_calculators) == {"dwell_time", "task_load"}
