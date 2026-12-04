from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket

from sqlalchemy.exc import SQLAlchemyError

from app.infrastructure.redis_client import RedisClient, RedisUnavailableError
from app.orchestration.event_processor import EventProcessor

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)


class AnalyticsWorker:
    def __init__(
        self,
        redis_client: RedisClient,
        event_processor: EventProcessor,
        consumer_name: str | None = None,
        batch_size: int = 10,
        block_ms: int = 1000,
        base_backoff: float = 1.0,
        max_backoff: float = 30.0,
    ) -> None:
        self._redis = redis_client
        self._processor = event_processor
        self._consumer_name = consumer_name or f"worker-{socket.gethostname()}-{os.getpid()}"
        self._batch_size = batch_size
        self._block_ms = block_ms
        self._base_backoff = base_backoff
        self._max_backoff = max_backoff
        self._stop_event = asyncio.Event()

    def request_shutdown(self) -> None:
        if not self._stop_event.is_set():
            logger.info("Shutdown signal received, finishing current task...")
            self._stop_event.set()

    def _install_signal_handlers(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, self.request_shutdown)
            except NotImplementedError:
                signal.signal(sig, lambda _s, _f: self.request_shutdown())

    async def _connect_with_backoff(self) -> None:
        backoff = self._base_backoff
        while not self._stop_event.is_set():
            try:
                await self._redis.connect()
                await self._redis.ensure_consumer_group()
                return
            except RedisUnavailableError as exc:
                logger.warning("Redis unavailable during startup (%s). Retrying in %.1fs", exc, backoff)
                await self._sleep_or_stop(backoff)
                backoff = min(backoff * 2, self._max_backoff)

    async def _sleep_or_stop(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def run(self) -> None:
        self._install_signal_handlers()
        logger.info("Starting analytics worker: %s", self._consumer_name)

        await self._connect_with_backoff()
        backoff = self._base_backoff

        try:
            while not self._stop_event.is_set():
                try:
                    events = await self._redis.read_events(
                        consumer_name=self._consumer_name,
                        count=self._batch_size,
                        block_ms=self._block_ms,
                    )
                    backoff = self._base_backoff

                    for event in events:
                        await self._processor.process_event(event.payload)
                        await self._redis.ack_event(event.message_id)
                        if self._stop_event.is_set():
                            break

                except (RedisUnavailableError, SQLAlchemyError, OSError) as exc:
                    logger.error("Backend error (%s). Retrying in %.1fs", exc, backoff)
                    await self._sleep_or_stop(backoff)
                    backoff = min(backoff * 2, self._max_backoff)
                except Exception as exc:
                    logger.exception("Unexpected error in worker loop: %s", exc)
                    await self._sleep_or_stop(backoff)
                    backoff = min(backoff * 2, self._max_backoff)
        finally:
            await self._redis.close()
            logger.info("Analytics worker stopped gracefully")


async def main() -> None:
    redis_url = os.getenv("REDIS_URL", "redis://cache:6379/0")
    redis_client = RedisClient(redis_url=redis_url)
    processor = EventProcessor()
    worker = AnalyticsWorker(redis_client=redis_client, event_processor=processor)
    await worker.run()


if __name__ == "__main__":
    asyncio.run(main())