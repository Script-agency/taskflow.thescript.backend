from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import settings
from app.infrastructure.redis_client import RedisClient, RedisUnavailableError, StreamEvent
from app.infrastructure.service_php_client import create_background_php_client
from app.orchestration.event_processor import (
    EventProcessingError,
    EventProcessor,
    build_default_event_processor,
)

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
        reclaim_idle_ms: int = 60_000,
        base_backoff: float = 1.0,
        max_backoff: float = 30.0,
    ) -> None:
        self._redis = redis_client
        self._processor = event_processor
        self._consumer_name = consumer_name or f"worker-{socket.gethostname()}-{os.getpid()}"
        self._batch_size = batch_size
        self._block_ms = block_ms
        self._reclaim_idle_ms = reclaim_idle_ms
        self._base_backoff = base_backoff
        self._max_backoff = max_backoff
        self._stop_event = asyncio.Event()
        self._installed_loop_signals: list[signal.Signals] = []

    def request_shutdown(self) -> None:
        if not self._stop_event.is_set():
            logger.info("Shutdown signal received, finishing current task...")
            self._stop_event.set()

    def _install_signal_handlers(self) -> None:
        loop = asyncio.get_running_loop()
        self._installed_loop_signals = []
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, self.request_shutdown)
                self._installed_loop_signals.append(sig)
            except NotImplementedError:
                signal.signal(sig, lambda _s, _f: self.request_shutdown())

    def _remove_signal_handlers(self) -> None:
        if not self._installed_loop_signals:
            return
        loop = asyncio.get_running_loop()
        for sig in self._installed_loop_signals:
            loop.remove_signal_handler(sig)
        self._installed_loop_signals = []

    async def _connect_with_backoff(self) -> None:
        backoff = self._base_backoff
        while not self._stop_event.is_set():
            try:
                await self._redis.connect()
                await self._redis.ensure_consumer_group()
                return
            except RedisUnavailableError as exc:
                logger.warning(
                    "Redis unavailable during startup (%s). Retrying in %.1fs",
                    exc,
                    backoff,
                )
                await self._sleep_or_stop(backoff)
                backoff = min(backoff * 2, self._max_backoff)

    async def _sleep_or_stop(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
        except TimeoutError:
            pass

    async def _process_and_ack(self, event: StreamEvent) -> bool:
        if event.payload.get("__invalid_json__"):
            logger.error(
                "Invalid JSON in stream message %s; acknowledging poison event: %s",
                event.message_id,
                event.payload.get("raw"),
            )
            await self._redis.ack_event(event.message_id)
            return False

        executed = await self._processor.process_event(
            event.payload,
            message_id=event.message_id,
        )
        if not executed:
            raise EventProcessingError(
                f"No handlers executed for stream message {event.message_id}"
            )

        await self._redis.ack_event(event.message_id)
        return True

    async def run(self) -> None:
        self._install_signal_handlers()
        logger.info("Starting analytics worker: %s", self._consumer_name)

        await self._connect_with_backoff()
        backoff = self._base_backoff

        try:
            while not self._stop_event.is_set():
                try:
                    reclaimed = await self._redis.reclaim_stale_events(
                        consumer_name=self._consumer_name,
                        min_idle_time_ms=self._reclaim_idle_ms,
                        count=self._batch_size,
                    )
                    for event in reclaimed:
                        await self._process_and_ack(event)
                        if self._stop_event.is_set():
                            break

                    if self._stop_event.is_set():
                        break

                    events = await self._redis.read_events(
                        consumer_name=self._consumer_name,
                        count=self._batch_size,
                        block_ms=self._block_ms,
                    )
                    backoff = self._base_backoff

                    for event in events:
                        await self._process_and_ack(event)
                        if self._stop_event.is_set():
                            break

                except (
                    RedisUnavailableError,
                    SQLAlchemyError,
                    EventProcessingError,
                    ValueError,
                    OSError,
                ) as exc:
                    logger.error("Event processing error (%s). Retrying in %.1fs", exc, backoff)
                    await self._sleep_or_stop(backoff)
                    backoff = min(backoff * 2, self._max_backoff)
                except Exception as exc:  # noqa: BLE001
                    logger.error("Event processing error (%s). Retrying in %.1fs", exc, backoff)
                    await self._sleep_or_stop(backoff)
                    backoff = min(backoff * 2, self._max_backoff)
        finally:
            self._remove_signal_handlers()
            await self._redis.close()
            logger.info("Analytics worker stopped gracefully")


async def main() -> None:
    redis_url = os.getenv("REDIS_URL", settings.redis_url)
    mysql_dsn = os.getenv("MYSQL_DSN", settings.mysql_dsn)
    php_api_url = os.getenv("PHP_API_URL", settings.php_api_url)
    raw_verify_ssl = os.getenv("PHP_API_VERIFY_SSL")
    php_verify_ssl = (
        settings.php_api_verify_ssl
        if raw_verify_ssl is None
        else raw_verify_ssl.strip().lower() in {"1", "true", "yes", "on"}
    )
    engine = create_async_engine(mysql_dsn, pool_pre_ping=True)
    redis_client = RedisClient(redis_url=redis_url)
    php_client = create_background_php_client(php_api_url, verify_ssl=php_verify_ssl)
    await php_client.connect()
    processor = build_default_event_processor(
        engine,
        php_client=php_client,
        redis_client=redis_client,
    )
    worker = AnalyticsWorker(redis_client=redis_client, event_processor=processor)
    try:
        await worker.run()
    finally:
        await php_client.close()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
