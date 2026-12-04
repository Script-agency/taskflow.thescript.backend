from unittest.mock import AsyncMock

import pytest

from app.infrastructure.redis_client import StreamEvent
from app.orchestration.event_processor import EventProcessor, build_default_event_processor
from app.worker import AnalyticsWorker


@pytest.mark.asyncio
async def test_worker_reclaims_stale_and_acks_only_after_success():
    redis_mock = AsyncMock()
    processor = EventProcessor()
    executed: list[tuple[str, int]] = []

    def make_handler(calc_name: str):
        async def _handler(payload):
            if payload.get("fail"):
                raise RuntimeError("DB failure")
            executed.append((calc_name, payload["task_id"]))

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
        payload={"__invalid_json__": True, "raw": "{bad"},
    )
    failing_event = StreamEvent(
        message_id="3-0",
        payload={"event_type": "task_created", "task_id": 20, "fail": True},
    )

    redis_mock.reclaim_stale_events.side_effect = [[stale_event], []]
    redis_mock.read_events.side_effect = [[bad_json_event, failing_event]]

    async def stop_on_sleep(_seconds: float) -> None:
        worker.request_shutdown()

    worker._sleep_or_stop = stop_on_sleep  # type: ignore[method-assign]

    await worker.run()

    assert executed == [("task_load", 10), ("summary", 10)]
    acked = [call.args[0] for call in redis_mock.ack_event.call_args_list]
    assert acked == ["1-0", "2-0"]
    assert "3-0" not in acked


def test_default_processor_registers_all_calculators():
    dummy_engine = AsyncMock()
    processor = build_default_event_processor(dummy_engine)
    assert set(processor.registered_calculators) == {"dwell_time", "task_load", "ktu", "summary"}
